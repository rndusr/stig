# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details
# http://www.gnu.org/licenses/gpl-3.0.txt

import base64
import os
import time
from collections import abc, namedtuple
from enum import Enum
from string import hexdigits as HEXDIGITS

from natsort import humansorted

from .. import ClientError
from ..base import TorrentAPIBase
from ..constants import MAX_TORRENT_FILE_SIZE
from ..filters import FileFilter, TorrentFilter
from ..utils import (URL, Bandwidth, Bool, BoolOrBandwidth, RatioLimitOrMode,
                     Response, SizeInBytes, SmartCmpPath)
from .torrent import Torrent, TorrentFields

from ...logging import make_logger  # isort:skip
log = make_logger(__name__)


class _TorrentCache():
    def __init__(self, raw_torrents=()):
        self._tdict = {}  # Map torrent IDs to Torrent objects

    def update(self, raw_torrents):
        # import time ; start = time.time()
        tdict = self._tdict
        for rt in raw_torrents:
            tid = rt['id']
            if tid in tdict:
                # Update existing torrent
                # log.debug('Updating torrent #%d, %d keys: %s', tid, len(rt), tuple(rt))
                tdict[tid].update(rt)
            else:
                # Add new torrent
                # log.debug('Adding torrent #%d, %d keys: %s', tid, len(rt), tuple(rt))
                tdict[tid] = Torrent(rt)
        # log.debug('Updated %d cached with %d new torrents in %.3fms',
        #           len(tdict), len(raw_torrents), (time.time()-start)*1000)

    def purge(self, existing_tids):
        """Remove torrents with IDs that are not in `existing_ids`"""
        tdict = self._tdict
        known_tids = set(tdict)
        removed_tids = known_tids.difference(existing_tids)
        if removed_tids:
            log.debug('Clearing cached torrents: %r', removed_tids)
        for tid in removed_tids:
            del tdict[tid]

    def remove(self, tids):
        """Remove torrents with IDs that are in `tids`, ignoring unknown IDs"""
        for tid in tids:
            self._tdict.pop(tid, None)

    def get(self, *ids):
        """Return tuple of Torrent objects"""
        if ids:
            ids = set(ids)
            return tuple(t for tid,t in self._tdict.items() if tid in ids)
        else:
            return tuple(self._tdict.values())

    def __len__(self):
        return len(self._tdict)

    def __repr__(self):
        tlist = ', '.join('#' + str(tid) for tid in self._tdict)
        return '<{cls} {tlist}>'.format(cls=type(self).__name__,
                                        tlist=tlist or '(empty)')


# The daemon considers torrents "recently active" if they changed during the last
# 60 seconds.  If our previous request is older than that, we have missed
# changes.  Leave some headroom for slow responses and the daemon's clock, which
# only has a resolution of 1 second.
RECENTLY_ACTIVE_MAX_AGE = 50

# Not every change makes a torrent "recently active", e.g. queue position, rate
# limits, tracker errors and scrape results don't.  Request all torrents every
# once in a while to pick those up.
FULL_SYNC_INTERVAL = 120

# full_at:    When all torrents were requested
# synced_at:  When all or only recently active torrents were requested
# session_id: TransmissionRPC.session_id at the time
_Sync = namedtuple('_Sync', ('full_at', 'synced_at', 'session_id'))


# Oldest 'rpc-version-semver' that understands the 'labels' argument of 'torrent-add'
LABELS_SEMVER = (5, 3, 0)

# Oldest 'rpc-version-semver' that understands sequential downloading
SEQUENTIAL_SEMVER = (6, 0, 0)
SEQUENTIAL_UNSUPPORTED = ('Daemon does not support sequential download (needs Transmission 4.1.0 or newer)')


def _sequential_msg(name, enabled, from_piece):
    if enabled:
        return f'{name}: Sequential download from piece #{from_piece}'
    else:
        return f'{name}: Non-sequential download'


class TorrentAPI(TorrentAPIBase):
    """High-level abstraction of the Transmission RPC protocol"""

    def __init__(self, rpc):
        self.rpc = rpc
        self._tcache = _TorrentCache()
        self._syncs = {}  # Map sets of RPC fields to _Sync objects

    def clearcache(self):
        """Remove all torrents from cache"""
        self._tcache.purge(existing_tids=())
        self._syncs.clear()

    async def _daemon_supports(self, semver):
        """
        Whether the daemon's RPC version is at least `semver`

        Daemons that don't report 'rpc-version-semver' are older than 5.3.0,
        which is where it was introduced.
        """
        if not self.rpc.connected:
            log.debug("Autoconnecting to determine daemon RPC version")
            await self.rpc.connect()
        rpcversion = self.rpc.rpcversion_semver
        return rpcversion is not None and rpcversion >= semver

    @staticmethod
    async def _request(method, *args, **kwargs):
        try:
            result = await method(*args, **kwargs)
        except ClientError as e:
            return Response(success=False, result=None, errors=(str(e),))
        else:
            return Response(success=True, result=result)

    async def _map_tid_to_torrent_values(self, torrents, keys):
        """
        Map torrent ID to Torrent value(s)

        If `keys` lists only one key, the returned map maps each torrent's ID to
        its value of that key.

        If `keys` lists two or more keys, the returned map maps torrent IDs to a
        dict that maps keys to each torrent's value for that key.

        The result is returned attached to a Response instance via the attribute
        'torrent_values'.
        """
        response = await self.torrents(torrents, keys=('id',) + tuple(keys))
        if not response.success:
            return Response(success=False, torrent_values={}, errors=response.errors)
        else:
            if len(keys) == 1:
                key = keys[0]
                torrent_values = {t['id']:t[key] for t in response.torrents}
            else:
                torrent_values = {t['id']:{key:t[key] for key in keys}
                                  for t in response.torrents}
            return Response(success=True, torrent_values=torrent_values)

    async def _abs_download_path(self, path):
        """Turn relative `path` into absolute path based on default download path"""
        if not os.path.isabs(path):
            response = await self._request(self.rpc.session_get)
            if not response.success:
                return Response(success=False, path=None, errors=response.errors)
            else:
                download_dir = response.result['download-dir']
                abs_path = os.path.normpath(os.path.join(download_dir, path))
                return Response(success=True, path=SmartCmpPath(abs_path))
        return Response(success=True, path=SmartCmpPath(path))

    async def add(self, torrent, stopped=False, path=None, labels=[], sequential=None):
        """
        Add torrent from file, URL or hash

        torrent: Path to local file, web/magnet link or hash
        stopped: False to start downloading immediately, True otherwise
        path:    Download directory or `None` for default directory
        labels:  List of labels
        sequential: Piece to start sequential downloading at or `None` to let
                    the daemon decide the piece order

        Return Response with the following properties:
            torrent: Torrent object with the keys 'id' and 'name' if the
                     torrent could be added or if it already exists, otherwise
                     None
            success: False if torrent could not be added or already exists,
                     True otherwise
            msgs:    List of info messages
            errors:  List of error messages
        """
        torrent_str = torrent
        args = {'paused': bool(stopped), 'labels': labels}

        warnings = []
        if sequential is not None:
            if await self._daemon_supports(SEQUENTIAL_SEMVER):
                args['sequential_download'] = True
                args['sequential_download_from_piece'] = sequential
            else:
                # Adding the torrent is more important than the piece order
                warnings.append(SEQUENTIAL_UNSUPPORTED)

        if path is not None:
            response = await self._abs_download_path(path)
            if not response.success:
                return Response(success=False, torrent=None, errors=response.errors)
            else:
                args['download-dir'] = response.path

        # Check if torrent_str is path to local torrent file
        torrent_path = os.path.expanduser(torrent_str)
        if os.path.exists(torrent_path):
            try:
                torrent_file_size = os.path.getsize(torrent_path)
            except OSError:
                return Response(success=False, torrent=None,
                                errors=('Torrent file vanished: %r' % (torrent_str,)))
            else:
                if torrent_file_size > MAX_TORRENT_FILE_SIZE:
                    e = '%s is bigger than %s: %s (%s bytes)' % (
                        torrent_str, MAX_TORRENT_FILE_SIZE,
                        SizeInBytes(torrent_file_size), torrent_file_size)
                    return Response(success=False, torrent=None, errors=(e,))

            # Read local file
            try:
                with open(torrent_path, 'rb') as f:
                    args['metainfo'] = str(base64.b64encode(f.read(MAX_TORRENT_FILE_SIZE)),
                                           encoding='ascii')
            except OSError as e:
                return Response(success=False, torrent=None,
                                errors=('%s: %s' % (e.strerror, torrent_path),))
        elif len(torrent_str) == 40 and all(c in HEXDIGITS for c in torrent_str):
            # Convert hash to magnet link
            args['filename'] = 'magnet:?xt=urn:btih:' + torrent_str
        else:
            # It's either a link or a torrent file on the server - let the
            # daemon figure it out
            args['filename'] = torrent_str

        response = await self._request(self.rpc.torrent_add, **args)
        if not response.success:
            errors = []
            for error in response.errors:
                if 'Invalid or corrupt' in error:
                    errors.append('Torrent file is corrupt or doesn\'t exist: %r' % torrent_str)
                else:
                    errors.append(error)
            return Response(success=False, torrent=None, msgs=response.msgs, errors=errors)
        else:
            result = response.result
            errors = ()
            msgs = ()
            if 'torrent-duplicate' in result:
                info = result['torrent-duplicate']
                errors = ('Torrent already exists: ' + info['name'],)
                success = False
            elif 'torrent-added' in result:
                info = result['torrent-added']
                msgs = ['Added %s' % info['name']]
                success = True
                errors = tuple(warnings)
                # Before RPC version 5.3.0 torrent-add did not take the
                # labels argument, so we have to send a follow-up request.
                if labels and not await self._daemon_supports(LABELS_SEMVER):
                    response = await self.labels_add((info['id'],), labels)
                    success = response.success
                    if response.success:
                        msgs.append('Labeled %s with %s' % (info['name'], ', '.join(labels)))
                    else:
                        errors = (*errors,
                                  'Could not label added torrents: %s' % response.errors)
            else:
                raise RuntimeError('Malformed response: %r' % (result,))
            torrent = Torrent({'id': info['id'], 'name': info['name']})
            return Response(success=success, torrent=torrent, msgs=msgs, errors=errors)


    async def _request_torrents(self, fields, ids=None):
        """
        Make 'torrent-get' RPC request

        Return a Response object with 'raw_torrents' set to a tuple of torrents
        according to the RPC spec.
        """
        from time import time
        start = time()

        if 'id' not in fields:
            fields = ('id',) + tuple(fields)
        try:
            if ids is None:
                # Request all IDs
                raw_tlist = await self.rpc.torrent_get(fields=fields)
            else:
                if len(ids) > 0:
                    # Request given IDs
                    raw_tlist = await self.rpc.torrent_get(fields=fields, ids=ids)
                else:
                    # No IDs (i.e. empty torrent list) requested
                    raw_tlist = []
        except ClientError as e:
            return Response(success=False, raw_torrents=(), errors=(str(e),))
        else:
            self._tcache.update(raw_tlist)

            # If we just got a list of all torrents, we can check for torrents
            # that we still have cached but don't exist anymore and purge them.
            if ids is None:
                tids = tuple(t['id'] for t in raw_tlist)
                self._tcache.purge(existing_tids=tids)

            log.debug('Requested %d torrents in %.3fms', len(raw_tlist), (time() - start) * 1e3)
            return Response(success=True, raw_torrents=raw_tlist)

    def _can_sync_incrementally(self, sync):
        now = time.time()
        # Negative ages mean the clock was changed
        return (sync is not None
                and sync.session_id == self.rpc.session_id
                and 0 <= now - sync.synced_at < RECENTLY_ACTIVE_MAX_AGE
                and 0 <= now - sync.full_at < FULL_SYNC_INTERVAL)

    async def _sync_torrents(self, fields):
        """
        Bring `fields` of all cached torrents up to date

        Request only recently active torrents if that is enough, otherwise
        request all torrents.

        Return a Response object with only 'success' and 'errors' set.
        """
        key = frozenset(fields)
        sync = self._syncs.get(key)

        if self._can_sync_incrementally(sync):
            started = time.time()
            try:
                result = await self.rpc.torrent_get(fields=fields, ids='recently-active')
            except ClientError as e:
                return Response(success=False, errors=(str(e),))

            # While we were waiting for the response, the daemon may have been
            # restarted, `sync` may have been invalidated or become too old.
            if (isinstance(result, dict) and 'removed' in result
                    and self._syncs.get(key) is sync
                    and self._can_sync_incrementally(sync)):
                self._tcache.update(result['torrents'])
                self._tcache.remove(result['removed'])
                self._syncs[key] = sync._replace(synced_at=started)
                log.debug('Updated %d recently active torrents, removed %d',
                          len(result['torrents']), len(result['removed']))
                return Response(success=True)
            log.debug('Recently active torrents are not sufficient - requesting all torrents')

        started = time.time()
        response = await self._request_torrents(fields)
        if response.success:
            # Forget about fields nobody is interested in anymore
            self._syncs = {k: s for k,s in self._syncs.items()
                           if self._can_sync_incrementally(s)}
            self._syncs[key] = _Sync(full_at=started, synced_at=started,
                                     session_id=self.rpc.session_id)
        return Response(success=response.success, errors=response.errors)

    async def _get_torrents_incrementally(self, keys, tfilter=None):
        """
        Same as `_get_torrents_by_filter`, but avoid requesting unchanged torrents

        Filters are applied to the cache, so this makes only one request for the
        combined keys of `keys` and `tfilter`.
        """
        if isinstance(tfilter, str):
            tfilter = TorrentFilter(tfilter)
        keys = ('ALL',) if keys == 'ALL' else tuple(keys)
        if tfilter is not None:
            keys += tuple(tfilter.needed_keys)

        response = await self._sync_torrents(TorrentFields(*keys))
        if not response.success:
            return Response(success=False, torrents=(), errors=response.errors)

        tlist = self._tcache.get()
        if tfilter is None:
            return Response(success=True, torrents=tlist)
        else:
            return self._make_filter_response(tfilter, tuple(tfilter.apply(tlist)))

    def _get_torrents_from_cache(self, ids):
        """
        Get torrents from internal cache without making a request

        Return the same Response object as `_request_torrents`
        """
        from time import time
        start = time()
        errors = []
        if ids is None:
            # All torrents requested
            tlist = self._tcache.get()
        elif not ids:
            # No torrents requested
            tlist = ()
        else:
            tlist = self._tcache.get(*ids)

            # Provide error for requested IDs that don't exist
            existing_ids = set(t['id'] for t in tlist)
            for tid in ids:
                if tid not in existing_ids:
                    errors.append('No torrent with ID: %d' % tid)

        # Success if we found any torrents or no torrents were requested
        success = len(tlist) > 0 or not ids
        log.debug('Got %d cached torrents in %.3fms', len(tlist), (time() - start) * 1e3)
        return Response(success=success, torrents=tlist, errors=errors)

    async def _get_torrents_by_ids(self, keys, ids=None, from_cache=False):
        """
        Return a Response object with 'torrents' set to a tuple of Torrents

        keys:       'ALL' for all supported Torrent keys or a sequence of key
                    strings (see TorrentBase.TYPES for available keys)
        ids:        None for all torrents or a sequence of wanted IDs
        from_cache: Whether to try to get the torrents from a previous request
        """
        if keys == 'ALL':
            fields = TorrentFields(keys)
        else:
            fields = TorrentFields(*keys)

        if from_cache:
            response = self._get_torrents_from_cache(ids)

            all_fields_available = True
            for t in response.torrents:
                for field in fields:
                    if field not in t:
                        log.debug('Torrent %r is missing field: %r', t, field)
                        all_fields_available = False
                        break
            if all_fields_available:
                log.debug('Returning torrents from cache')
                return response
            else:
                log.debug('Some fields are missing from torrent - enforcing request')

        response = await self._request_torrents(fields, ids)
        if not response.success:
            return Response(success=False, torrents=(), errors=response.errors)
        else:
            return self._get_torrents_from_cache(ids)

    async def _get_torrents_by_filter(self, keys, tfilter=None, from_cache=False):
        """
        Return a Response object with 'torrents' set to a tuple of Torrents

        keys:       See _get_torrents_by_ids
        tfilter:    A TorrentFilter instance or None to get all torrents
        from_cache: Whether to try to get the torrents from a previous request
        """
        if tfilter is None:
            log.debug('Looking for all torrents with keys: %s', keys)
            # No filter specified - just return all torrents with the specified keys
            return await self._get_torrents_by_ids(keys=keys, from_cache=from_cache)
        else:
            log.debug('Looking for %s torrents with keys: %s', tfilter, keys)
            if isinstance(tfilter, str):
                tfilter = TorrentFilter(tfilter)

            tlist = ()

            # Request all torrents with the keys needed to filter them
            log.debug('Requesting full list with filter keys: %s', tfilter.needed_keys)
            response = await self._get_torrents_by_ids(keys=tfilter.needed_keys,
                                                       from_cache=from_cache)
            if not response.success:
                return Response(success=False, torrents=(), errors=response.errors)
            else:
                # Find IDs of torrents that match tfilter
                wanted_ids = tuple(t['id'] for t in tfilter.apply(response.torrents))
                log.debug('Wanted IDs: %s', wanted_ids)
                if len(wanted_ids) > 0:
                    # Get only wanted torrents with all wanted keys
                    response = await self._get_torrents_by_ids(keys, wanted_ids,
                                                               from_cache=from_cache)
                    if not response.success:
                        return Response(success=False, torrents=(), errors=response.errors)
                    else:
                        tlist = tuple(response.torrents)

            return self._make_filter_response(tfilter, tlist)

    @staticmethod
    def _make_filter_response(tfilter, tlist):
        success = len(tlist) > 0
        msgs = errors = ()
        if not success:
            errors = ('No matching torrents: %s' % (tfilter,),)
        else:
            msgs = ('Found %d %s torrent%s' %
                    (len(tlist), tfilter, '' if len(tlist) == 1 else 's'),)
        return Response(success=success, torrents=tlist, msgs=msgs, errors=errors)

    async def torrents(self, torrents=None, keys='ALL', from_cache=False, incremental=False):
        """
        Get torrents

        torrents:   Sequence of torrent IDs, TorrentFilter object (or its string
                    representation) or None for all torrents
        keys:       tuple of Torrent keys to fetch or 'ALL' for all torrents
        from_cache: Whether to try to get the torrents from a previous request
        incremental: Whether to request only torrents that changed since the
                    previous incremental call with the same keys if possible.
                    This is meant for polling.  Some values, e.g. tracker
                    errors, may be up to FULL_SYNC_INTERVAL seconds old.
                    Ignored if `torrents` is a sequence of IDs.

        Return Response with the following properties:
            torrents: Tuple of Torrent objects with requested torrents
            success:  False if no torrents were found, True otherwise
            msgs:     List of info messages
            errors:   List of error messages
        """
        if incremental and (torrents is None or isinstance(torrents, (str, TorrentFilter))):
            return await self._get_torrents_incrementally(keys, tfilter=torrents)
        elif torrents is None:
            return await self._get_torrents_by_ids(keys, from_cache=from_cache)
        elif isinstance(torrents, (str, TorrentFilter)):
            return await self._get_torrents_by_filter(keys, tfilter=torrents,
                                                      from_cache=from_cache)
        elif (isinstance(torrents, abc.Sequence) and
              all(isinstance(id, int) for id in torrents)):
            return await self._get_torrents_by_ids(keys, ids=torrents,
                                                   from_cache=from_cache)
        else:
            raise ValueError("Invalid 'torrents' argument: %r" % (torrents,))


    async def _torrent_action(self, method, torrents=None, method_args={},
                              check=None, check_keys=()):
        """
        Helper method that operates on torrents (start, stop, remove, etc)

        method:      Any method from TransmissionRPC that accepts torrent ids
        torrents:    See `torrents` method
        method_args: Dictionary with keyword arguments for method (except 'ids')
        check:       None or callable that is called with every torrent; must
                     return a 2-tuple of (SUCCESS, MESSAGE) where SUCCESS is
                     evaluated as bool and MESSAGE a string or None.  If SUCCESS
                     evaluates to True, `method` is applied to the torrent,
                     otherwise not.
        check_keys:  List of Torrent keys the check function needs ('id' and
                     'name' are always included)

        Return Response with the following properties:
            torrents: Tuple of Torrents that `method` was applied to with the
                      keys 'id' and 'name'
            success:  True if `method` was successfully applied to at least one
                      torrent, False otherwise
            msgs:     List of info messages
            errors:   List of error messages
        """
        # Always provide some basic keys
        check_keys = set(tuple(check_keys) + ('id', 'name'))

        msgs = []
        errors = []
        response = await self.torrents(torrents, keys=check_keys)
        if not response.success:
            return Response(success=False, torrents=(), errors=response.errors)
        else:
            msgs.extend(response.msgs)
            errors.extend(response.errors)

        if check is None:
            tlist = response.torrents
        else:
            # Filter torrents through check function
            tlist = []
            for t in response.torrents:
                passed, msg = check(t)
                if passed:
                    tlist.append(t)
                    if msg is not None:
                        msgs.append(msg)
                else:
                    if msg is not None:
                        errors.append(str(msg))

        # Apply method to torrents that passed the check function
        if len(tlist) <= 0:
            return Response(success=False, torrents=(), msgs=msgs, errors=errors)
        else:
            try:
                # Ignore response because it is always {}, except for
                # 'torrent-get' requests, which this method is not meant for.
                ids = tuple(t['id'] for t in tlist)
                # log.debug('Sending %s(%s) for IDs: %s', method.__qualname__,
                #           ', '.join(('%s=%r' % (k,v) for k,v in method_args.items())),
                #           ids)
                await method(ids=ids, **method_args)
            except ClientError as e:
                errors.append(str(e))
                return Response(success=False, torrents=(), msgs=msgs, errors=errors)
            else:
                return Response(success=True, torrents=tuple(tlist), msgs=msgs, errors=errors)
            finally:
                # Changed settings don't necessarily make a torrent "recently
                # active" and moving one torrent in the queue affects others.
                self._syncs.clear()

    async def stop(self, torrents):
        """
        Stop down-/uploading torrents

        torrents: See `torrents` method

        Return Response with the following properties:
            torrents: Tuple of stopped Torrents with the keys 'id' and 'name'
            success:  True if any torrents were stopped, False otherwise
            msgs:     List of info messages
            errors:   List of error messages
        """
        def check(t):
            if t['status'].STOPPED in t['status']:
                return (False, 'Already stopped: ' + t['name'])
            else:
                return (True, 'Stopping ' + t['name'])

        return await self._torrent_action(self.rpc.torrent_stop, torrents,
                                          check=check, check_keys=('status',))

    async def start(self, torrents, force=False):
        """
        Start down-/uploading torrents

        torrents: See `torrents` method
        force:    Start downloading even if download queue is active and full

        Return Response with the following properties:
            torrents: Tuple of started Torrents with the keys 'id' and 'name'
            success:  True if any torrents were started, False otherwise
            msgs:     List of info messages
            errors:   List of error messages
        """
        def check(t):
            if t['status'].STOPPED in t['status']:
                return (True, 'Starting ' + t['name'])
            else:
                return (False, 'Already started: ' + t['name'])

        if force:
            method = self.rpc.torrent_start_now
        else:
            method = self.rpc.torrent_start

        return await self._torrent_action(method, torrents,
                                          check=check, check_keys=('status',),
                                          method_args={'force':force})

    async def toggle_stopped(self, torrents, force=False):
        """
        Toggle down-/uploading torrents

        torrents: See `torrents` method
        force:    See `start` method

        Return Response with the following properties:
            torrents: Tuple of toggled Torrents with the keys 'id' and 'name'
            success:  True if any torrents were toggled, False otherwise
            msgs:     List of info messages
            errors:   List of error messages
        """
        response = await self.torrents(torrents, keys=('status',))
        if not response.success:
            return Response(success=False, torrents=(), errors=response.errors)

        stopped, running = [], []
        for t in response.torrents:
            if t['status'].STOPPED in t['status']:
                stopped.append(t)
            else:
                running.append(t)

        torrents = []
        msgs = []
        errors = []
        if len(running) > 0:
            response = await self.stop(tuple(t['id'] for t in running))
            torrents.extend(response.torrents)
            msgs.extend(response.msgs)
            errors.extend(response.errors)
        if len(stopped) > 0:
            response = await self.start(tuple(t['id'] for t in stopped), force=force)
            torrents.extend(response.torrents)
            msgs.extend(response.msgs)
            errors.extend(response.errors)

        return Response(success=len(torrents) > 0, torrents=torrents,
                        msgs=msgs, errors=errors)

    async def verify(self, torrents):
        """
        Verify torrents' downloaded data

        torrents: See `torrents` method

        Return Response with the following properties:
            torrents: tuple of to be verified Torrents with the keys 'id' and 'name'
            success:  True if any torrents are going to be verified, False otherwise
            msgs:     List of info messages
            errors:   List of error messages
        """
        def check(t):
            if t['status'].VERIFY in t['status']:
                if t['status'].QUEUED in t['status']:
                    return (False, 'Already queued for verification: ' + t['name'])
                else:
                    return (False, 'Already verifying: ' + t['name'])
            else:
                return (True, 'Verifying ' + t['name'])

        return await self._torrent_action(self.rpc.torrent_verify, torrents,
                                          check=check, check_keys=('status',))

    async def remove(self, torrents, delete=False):
        """
        Remove torrents

        torrents: See `torrents` method
        delete:   True to deleted downloaded files

        Return Response with the following properties:
            torrents: Tuple of removed Torrents with the keys 'id' and 'name'
            success:  True if any torrents were removed, False otherwise
            msgs:     List of info messages
            errors:   List of error messages
        """
        if delete:
            msg = 'Deleting %s (including files)'
        else:
            msg = 'Removing %s (keeping files)'

        def create_info_msg(t):
            return (True, msg % t['name'])

        return await self._torrent_action(self.rpc.torrent_remove, torrents,
                                          check=create_info_msg,
                                          method_args={'delete-local-data': delete})


    async def move(self, torrents, destination):
        """
        Change torrents' file system location

        torrents:    See `torrents` method
        destination: New path (relative paths are relative to the default
                     download path

        Return Response with the following properties:
            torrents: Tuple of moved Torrents with the keys 'id' and 'name'
            success:  True if any torrents were moved, False otherwise
            msgs:     List of info messages
            errors:   List of error messages
        """
        # Transmission wants an absolute path
        response = await self._abs_download_path(destination)
        if not response.success:
            return Response(success=False, torrents=(), errors=response.errors)
        else:
            destination = response.path

        def create_info_msg(t):
            if t['path'] != destination:
                return (True, 'Moving to %s: %s' % (destination, t['name']))
            else:
                return (False, 'Already in %s: %s' % (destination, t['name']))

        return await self._torrent_action(self.rpc.torrent_set_location, torrents,
                                          check=create_info_msg, check_keys=('path',),
                                          method_args={'move': True, 'location': destination})

    async def rename(self, tid, path, new_name):
        """
        Change the name of a torrent or one of its files or directories

        tid:      Torrent ID
        path:     Relative path in the torrent without the torrent's name or
                  anything that evaluates to False to rename the torrent itself
        new_name: New file or directory name; must not contain any directory
                  separators ("/") or be "." or ".."

        Return Response with the following properties:
            torrent: Torrent object with the keys 'id', 'name' and 'files' or
                     None in case of failure
            success: True if the torrent was renamed, False otherwise
            msgs:    List of info messages
            errors:  List of error messages
        """
        # Validate new_name
        if '/' in new_name:
            return Response(success=False, torrent=None,
                            errors=('New name must not contain "/": %s' % new_name,))
        for forbidden in ('.', '..'):
            if new_name == forbidden:
                return Response(success=False, torrent=None,
                                errors=('Illegal name: %s' % new_name,))

        # Fetch torrent
        response = await self._get_torrents_by_ids(ids=(tid,),
                                                   keys=('name', 'id', 'files', 'path'))
        if not response.success:
            return Response(success=False, torrent=None, errors=response.errors)
        else:
            torrent = response.torrents[0]

        # If no path given, rename the torrent itself
        if not path:
            path = torrent['name']

        # Rename a file or directory in the torrent
        else:
            # Prepend torrent name to path
            path = os.path.join(torrent['name'], os.path.normpath(path))

            # Create list of existing files and directories; make sure to
            # include directories that contain no files (that means we can't use
            # os.path.dirname(filepath))
            existing_paths = set()
            for file in torrent['files'].files:
                filepath = str(file['path-relative'])
                existing_paths.add(filepath)
                dirs = filepath.split(os.sep)
                for i in range(1, len(dirs)):
                    dirpath = os.path.join(*dirs[:i])
                    existing_paths.add(dirpath)

            # Check if old path exists in torrent's files
            if path not in existing_paths:
                return Response(success=False, torrent=None,
                                errors=('No such path: %s' % path,))

            # Check if path is already named new_name
            if os.path.basename(path) == new_name:
                return Response(success=False, torrent=None,
                                errors=('Already named %s: %s' % (new_name, path),))

            # Check if new_name would overwrite a file or directory
            new_filepath = os.path.join(os.path.dirname(path), new_name)
            if new_filepath in existing_paths:
                return Response(success=False, torrent=None,
                                errors=('Path already exists: %s' % new_filepath,))

        # Send the rename RPC call
        def create_info_msg(t):
            return (True, 'Renaming %s to %s' % (path, new_name))
        response = await self._torrent_action(self.rpc.torrent_rename_path, (torrent['id'],),
                                              check=create_info_msg, check_keys=('name',),
                                              method_args={'path': path, 'name': new_name})
        if not response.success:
            return Response(success=False, torrent=None, errors=response.errors)
        else:
            # Preserve info messages for final response
            msgs = response.msgs

        # Fetch new torrent data and return final response
        response = await self._get_torrents_by_ids(ids=(tid,),
                                                   keys=('name', 'id', 'files'))
        if not response.success:
            return Response(success=False, torrent=None, errors=response.errors)
        else:
            torrent = response.torrents[0]
            return Response(success=True, torrent=torrent, msgs=msgs)

    async def file_priority(self, torrents, files, priority):
        """
        Change download priority of individual torrent files

        torrents: See `torrents` method
        files:    FileFilter object (or its string representation), sequence
                  of (torrent ID, file ID) tuples or None for all files
        priority: One of the strings 'off', 'low', 'normal' or 'high'

        Return Response with the following properties:
            torrents: Tuple of matching Torrents with matching files with the
                      keys 'id', 'name' and 'files'
            success:  True if any file priorities were changed, False otherwise
            msgs:     List of info messages
            errors:   List of error messages
        """
        response = await self.torrents(torrents, keys=('name', 'files'))
        if not response.success:
            return Response(success=False, torrents=(), errors=response.errors)
        else:
            if isinstance(files, str):
                files = FileFilter(files)

            # Set filter_files to a lambda that takes a TorrentFileTree and
            # returns a list of TorrentFiles.
            if files is None:
                def filter_files(ftree):
                    return tuple(ftree.files)
            elif isinstance(files, FileFilter):
                def filter_files(ftree):
                    return tuple(files.apply(ftree.files))
            elif isinstance(files, abc.Sequence):
                def filter_files(ftree):
                    return tuple(f for f in ftree.files if f['id'] in files)
            else:
                raise ValueError("Invalid 'files' argument: %r" % (files,))

            torrent_ids = []
            msgs = []
            errors = []
            for t in humansorted(response.torrents, key=lambda t: t['name']):
                # Filter torrent's files
                flist = filter_files(t['files'])
                if files is None:
                    msgs.append('%d file%s: %s' %
                                (len(flist), '' if len(flist) == 1 else 's', t['name']))
                else:
                    if not flist:
                        errors.append('No matching files: %s' % (t['name'],))
                    else:
                        msgs.append('%d matching file%s: %s' %
                                    (len(flist), '' if len(flist) == 1 else 's', t['name']))
                success = len(flist) > 0

                # Transmission wants a list of file indexes.  For
                # aiotransmission, the 'id' field of a TorrentFile is a tuple:
                #     (<torrent ID>, <file index>)
                # (See aiotransmission.torrent._create_TorrentFileTree())
                findexes = tuple(f['id'][1] for f in flist)
                if findexes:
                    response = await self._set_files_priority(priority, t['id'], findexes)
                    if response.success:
                        torrent_ids.append(t['id'])
                    msgs.extend(response.msgs)
                    errors.extend(response.errors)

        if torrent_ids:
            response = await self.torrents(torrent_ids, keys=('id', 'name', 'files'))
            if not response.success:
                return Response(success=False, torrents=(), errors=response.errors)
            else:
                torrents = response.torrents
        return Response(success=success, torrents=torrents, msgs=msgs, errors=errors)

    async def _set_files_priority(self, priority, torrent_id, file_indexes):
        fi = tuple(file_indexes)
        log.debug('Setting priority of torrent #%d: %r: %s', torrent_id, priority, file_indexes)
        if priority in ('high', 'normal', 'low'):
            return await self._torrent_action(
                self.rpc.torrent_set, (torrent_id,),
                method_args={'priority-%s' % priority: fi, 'files-wanted': fi})
        elif priority == 'off':
            return await self._torrent_action(
                self.rpc.torrent_set, (torrent_id,),
                method_args={'files-unwanted': fi})
        else:
            raise ValueError('Invalid priority: {!r}'.format(priority))


    async def _limit_rate_absolute(self, torrents, direction, limit):
        if isinstance(limit, str):
            try:
                limit = BoolOrBandwidth(limit)
            except ValueError as e:
                return Response(success=False, torrents=(), errors=('%s: %r' % (e, limit),))
        if isinstance(limit, (float, int)):
            limit = BoolOrBandwidth(False) if limit < 0 or limit >= float('inf') else limit

        log.debug('Setting new %sload limit for torrents %s: %s', direction, torrents, limit)
        return await self._limit_rate(torrents, direction, get_new_limit=lambda _: limit)

    async def _limit_rate_relative(self, torrents, direction, adjustment):
        if isinstance(adjustment, str):
            try:
                adjustment = Bandwidth(adjustment)
            except ValueError as e:
                return Response(success=False, torrents=(), errors=('%s: %r' % (e, adjustment),))

        def add_to_current_limit(current_limit):
            log.debug('Adjusting %sload limit %r by %r', direction, current_limit, adjustment)
            return BoolOrBandwidth.adjust(current_limit, adjustment)

        return await self._limit_rate(torrents, direction, get_new_limit=add_to_current_limit)

    async def _limit_rate(self, torrents, direction, get_new_limit):
        response = await self._map_tid_to_torrent_values(torrents, keys=('limit-rate-' + direction,))
        if not response.success:
            return Response(success=False, torrent_set_args={}, errors=response.errors)
        else:
            current_limits = response.torrent_values
            log.debug('Current %sload rate limits: %r', direction, current_limits)

        # Generate 'torrent-set' arguments for each torrent ID.  To de-duplicate
        # requests (same args for multiple torrents), we map the args to a list
        # of torrent IDs, so we just append another ID for existing args.
        torrent_set_args = {}
        errors = {}
        for tid,cur_limit in current_limits.items():
            cur_limit = BoolOrBandwidth(cur_limit)
            new_limit = BoolOrBandwidth(get_new_limit(cur_limit))

            if new_limit == cur_limit:
                log.debug('Nothing to set: new:%r == cur:%r', new_limit, cur_limit)
                errors[tid] = 'Already %s' % cur_limit
                continue
            elif isinstance(new_limit, Bool):
                if new_limit and isinstance(cur_limit, (float, int)) and cur_limit < float('inf'):
                    errors[tid] = 'Already limited'
                    continue
                else:
                    log.debug('%sabling limit', 'En' if new_limit else 'Dis')
                    args = (('%sloadLimited' % direction, bool(new_limit)),)
            else:
                log.debug('Setting new limit: %r', new_limit)
                if new_limit >= float('inf'):
                    args = (('%sloadLimited' % direction, False),)
                else:
                    raw_limit = round(int(new_limit.copy(convert_to='B')) / 1000)  # Transmission expects kilobytes
                    args = (('%sloadLimited' % direction, True),
                            ('%sloadLimit' % direction, raw_limit))

            if args in torrent_set_args:
                torrent_set_args[args].append(tid)
            else:
                torrent_set_args[args] = [tid]

        # Send one 'torrent-set' request for each list of torrent IDs
        for args,tids in torrent_set_args.items():
            response = await self._torrent_action(self.rpc.torrent_set, tids,
                                                  method_args=dict(args))
            if not response.success:
                return Response(success=False, torrents=(), errors=response.errors)

        # Fetch torrents again and return Response with new rate limit messages
        all_tids = sum(torrent_set_args.values(), []) + list(errors)
        response = await self.torrents(all_tids, keys=('name', 'id', 'limit-rate-' + direction))
        if not response.success:
            return Response(success=False, torrents=(), errors=response.errors)
        msgs = []
        errormsgs = []
        success = False
        for t in response.torrents:
            if t['id'] in errors:
                errormsgs.append('%s %sload rate limit: %s' % (t['name'], direction, errors[t['id']]))
            else:
                success = True
                msgs.append('%s %sload rate limit: %s' % (t['name'], direction, t['limit-rate-' + direction]))
        return Response(success=success, torrents=response.torrents, msgs=msgs, errors=errormsgs)

    async def set_limit_rate_up(self, torrents, limit):
        """
        Limit upload rate for individual torrent(s)

        torrents: See `torrents` method
        limit:    Passed to `client.utils.BoolOrBandwidth`

        Return Response with the following properties:
            torrents: Tuple of Torrents with the keys 'id', 'name' and 'limit-rate-up'
            success:  True if any upload rate limits were changed, False otherwise
            msgs:     List of info messages
            errors:   List of error messages
        """
        return await self._limit_rate_absolute(torrents, 'up', limit)

    async def set_limit_rate_down(self, torrents, limit):
        """See `set_limit_rate_up`"""
        return await self._limit_rate_absolute(torrents, 'down', limit)

    async def adjust_limit_rate_up(self, torrents, adjustment):
        """
        Same as `set_limit_rate_up` but set new limit relative to current limit

        adjustment: Negative or positive number to add to the current limit of
                    each matching torrent (this is passed to
                    `client.utils.Bandwidth`)
        """
        return await self._limit_rate_relative(torrents, 'up', adjustment)

    async def adjust_limit_rate_down(self, torrents, adjustment):
        """See `adjust_limit_rate_up`"""
        return await self._limit_rate_relative(torrents, 'down', adjustment)


    async def set_limit_ratio(self, torrents, limit):
        """
        Set the ratio limit of individual torrents

        torrents: See `torrents` method
        limit:    `float, "default" or boolean string (e.g. "disabled", "true",
                  "no", etc)

        Return Response with the following properties:
            torrents: Tuple of matching Torrents with matching files with the
                      keys 'id', 'name' and 'limit-ratio'
            success:  True if any file priorities were changed, False otherwise
            msgs:     List of info messages
            errors:   List of error messages
        """
        response = await self.torrents(torrents, keys=('name', 'limit-ratio'))
        if not response.success:
            return Response(success=False, torrents=(), errors=response.errors)

        try:
            limit_or_mode = RatioLimitOrMode(limit)
        except ValueError as e:
            return Response(success=False, torrents=(), errors=('%s: %r' % (e, limit),))

        # RPC values for 'seedRatioMode' field:
        # 0 = /* follow the global settings */
        # 1 = /* override the global settings, seeding until a certain ratio */
        # 2 = /* override the global settings, seeding regardless of ratio */
        if isinstance(limit_or_mode, float):
            method_args = {'seedRatioLimit': limit, 'seedRatioMode': 1}
        elif limit_or_mode == 'default':
            method_args = {'seedRatioMode': 0}
        elif limit_or_mode:
            method_args = {'seedRatioMode': 1}
        else:
            method_args = {'seedRatioMode': 2}

        log.debug('Setting ratio limit: %r', method_args)

        def create_info_msg(t):
            if limit_or_mode == t['limit-ratio-mode']:
                return (False, 'Already set to %s: %s' % (limit_or_mode, t['name']))
            elif isinstance(limit_or_mode, float):
                return (True, 'Ratio limited to %s: %s' % (limit_or_mode, t['name']))
            elif limit_or_mode:
                return (True, 'Ratio limited to %s: %s' % (t['limit-ratio'], t['name']))
            else:
                return (True, 'Ratio limit disabled: %s' % (t['name'],))

        return await self._torrent_action(self.rpc.torrent_set, torrents, method_args=method_args,
                                          check=create_info_msg, check_keys=('limit-ratio', 'limit-ratio-mode',))


    async def tracker_add(self, torrents, urls):
        """
        Add tracker(s) to torrents

        torrents: See `torrents` method
        urls:     Iterable of announce URLs

        Return Response with the following properties:
            torrents: Tuple of Torrents with the keys 'id', 'name' and 'trackers'
            success:  True if any trackers were added, False otherwise
            msgs:     List of info messages
            errors:   List of error messages
        """
        if not urls:
            return Response(success=False, torrents=(), errors=('No URLs given',))

        # Transmission returns 'Invalid argument' if we try to add an existing
        # tracker, so first we check if any of our URLs already exist.
        response = await self.torrents(torrents, keys=('id', 'name', 'trackers',))
        if not response.success:
            return Response(success=False, torrents=(), errors=response.errors)
        else:
            tordict = {tor['id']:tor for tor in response.torrents}

        # Map torrent IDs to currently used URLs by that torrent
        old_url_dict = {torid:tuple(trk['url-announce'] for trk in torrent['trackers'])
                        for torid,torrent in tordict.items()}

        # Make sure URLs are comparable
        new_urls = [URL(url) for url in urls]

        # For each torrent, report any supplied URLs that are already used
        msgs = []
        errors = []
        for torid,old_urls in old_url_dict.items():
            for old_url in old_urls:
                if old_url in new_urls:
                    errors.append('%s: Tracker already exists: %s' % (tordict[torid]['name'], old_url))
                    new_urls.remove(old_url)

        # No URLs left to add?
        if not new_urls:
            return Response(success=False, torrents=(), errors=errors)

        for new_url in new_urls:
            msgs.append('%s: Adding tracker: %s' % (tordict[torid]['name'], new_url))

        # Add trackers
        args = {'trackerAdd': [str(url) for url in new_urls]}
        response = await self._torrent_action(self.rpc.torrent_set, torrents,
                                              method_args=args)
        if not response.success:
            errors.extend(response.errors)
            return Response(success=False, torrents=(), msgs=msgs, errors=errors)
        else:
            return Response(success=True, torrents=response.torrents, msgs=msgs, errors=errors)

    async def tracker_remove(self, torrents, urls, partial_match=False):
        """
        Remove tracker(s) from torrents

        torrents:      See `torrents` method
        urls:          Iterable of announce URLs
        partial_match: True if given URLs match existing URLs partially
                       (e.g. 'example.org' matches 'http://tracker.example.org/')

        Return Response with the following properties:
            torrents: Tuple of Torrents with the keys 'id', 'name' and 'trackers'
            success:  True if any trackers were removed, False otherwise
            msgs:     List of info messages
            errors:   List of error messages
        """
        if not urls:
            return Response(success=False, torrents=(), errors=('No URLs given',))

        # Get wanted torrent IDs
        response = await self.torrents(torrents, keys=('id',))
        if not response.success:
            return Response(success=False, torrents=(), errors=response.errors)
        else:
            torids = tuple(t['id'] for t in response.torrents)

        # Get raw tracker lists for the unaltered tracker IDs.  We need them
        # later to specify which trackers to remove.
        response = await self._request(self.rpc.torrent_get, ids=torids,
                                       fields=('id', 'name', 'trackers'))
        if not response.success or len(response.result) <= 0:
            return Response(success=False, torrents=(), errors=response.errors)
        else:
            raw_tor_dict = {raw_tor['id']:raw_tor for raw_tor in response.result}

        # Map torrent IDs to lists of IDs of matching trackers
        msgs = []
        errors = []
        remove_urls = urls
        matching_urls = []
        remove_ids = {}
        for torid,raw_tor in raw_tor_dict.items():
            remove_ids[torid] = []
            for raw_trk in raw_tor['trackers']:
                existing_url = raw_trk['announce']
                for remove_url in remove_urls:
                    if remove_url == existing_url or partial_match and remove_url in existing_url:
                        remove_ids[torid].append(raw_trk['id'])
                        matching_urls.append(remove_url)
                        msgs.append('%s: Removing tracker: %s' % (raw_tor['name'], existing_url))

            if len(remove_ids[torid]) <= 0:
                # No matching trackers for this torrent
                del remove_ids[torid]

        # Report error if no matching trackers were found for a given URL
        for mismatch in set(remove_urls).difference(matching_urls):
            errors.append('No matching trackers found: %r' % mismatch)

        # Finally remove trackers from torrents
        if remove_ids:
            for torid,trkids in remove_ids.items():
                response = await self._torrent_action(self.rpc.torrent_set, (torid,),
                                                      method_args={'trackerRemove': trkids})
                if not response.success:
                    return Response(success=False, torrents=(), errors=response.errors)

        # Get new torrent list with newly added trackers
        response = await self.torrents(tuple(remove_ids), keys=('id', 'name', 'trackers'))
        if not response.success:
            errors.extend(response.errors)
            return Response(success=False, torrents=(), msgs=msgs, errors=errors)
        else:
            return Response(success=True, torrents=response.torrents, msgs=msgs, errors=errors)

    async def tracker_replace(self, torrents, old_url, new_url, partial_match=True):
        """
        Replace tracker announce URL with a new URL on torrents

        torrents:      See `torrents` method
        old_url:       Existing announce URL (exact or partial match)
        new_url:       New announce URL to replace it with
        partial_match: True if old_url matches existing URLs partially
                       (e.g. 'example.org' matches 'http://tracker.example.org/')

        Return Response with the following properties:
            torrents: Tuple of Torrents with the keys 'id', 'name' and 'trackers'
            success:  True if any trackers were replaced, False otherwise
            msgs:     List of info messages
            errors:   List of error messages
        """
        if not old_url or not new_url:
            return Response(success=False, torrents=(), errors=('Old and new URL must be provided',))

        if old_url == new_url:
            return Response(success=False, torrents=(), errors=('Old and new URL are identical',))

        # Get wanted torrent IDs
        response = await self.torrents(torrents, keys=('id',))
        if not response.success:
            return Response(success=False, torrents=(), errors=response.errors)
        elif len(response.torrents) <= 0:
            return Response(success=False, torrents=(), errors=('No torrents matched',))
        else:
            torids = tuple(t['id'] for t in response.torrents)

        # Get raw tracker lists for unaltered tracker IDs.
        response = await self._request(self.rpc.torrent_get, ids=torids,
                                       fields=('id', 'name', 'trackers'))
        if not response.success or len(response.result) <= 0:
            return Response(success=False, torrents=(), errors=response.errors)
        else:
            raw_tor_dict = {raw_tor['id']: raw_tor for raw_tor in response.result}

        msgs = []
        errors = []
        replaced_torids = set()

        for torid, raw_tor in raw_tor_dict.items():
            matching_trk_ids = []
            for raw_trk in raw_tor['trackers']:
                existing_url = raw_trk['announce']
                if old_url == existing_url or partial_match and old_url in existing_url:
                    matching_trk_ids.append(raw_trk['id'])
                    msgs.append('%s: Replacing tracker: %s -> %s' % (raw_tor['name'], existing_url, new_url))

            if not matching_trk_ids:
                continue

            existing_announce_urls = tuple(trk['announce'] for trk in raw_tor['trackers'])
            if str(new_url) not in existing_announce_urls:
                add_resp = await self._torrent_action(self.rpc.torrent_set, (torid,),
                                                      method_args={'trackerAdd': [str(new_url)]})
                if not add_resp.success:
                    errors.extend(add_resp.errors)
                    continue

            rem_resp = await self._torrent_action(self.rpc.torrent_set, (torid,),
                                                  method_args={'trackerRemove': matching_trk_ids})
            if not rem_resp.success:
                errors.extend(rem_resp.errors)
                continue

            replaced_torids.add(torid)

        if not replaced_torids:
            if not errors:
                errors.append('No matching trackers found: %r' % old_url)
            return Response(success=False, torrents=(), msgs=msgs, errors=errors)

        # Get new torrent list with updated trackers
        response = await self.torrents(tuple(replaced_torids), keys=('id', 'name', 'trackers'))
        if not response.success:
            errors.extend(response.errors)
            return Response(success=False, torrents=(), msgs=msgs, errors=errors)
        else:
            return Response(success=True, torrents=response.torrents, msgs=msgs, errors=errors)

    async def announce(self, torrents):
        """
        Announce torrents to their tracker(s)

        torrents: See `torrents` method

        Return Response with the following properties:
            torrents: Tuple of Torrents with the keys 'id' and 'name'
            success:  True if any torrents were found, False otherwise
            msgs:     List of info messages
            errors:   List of error messages
        """
        def check(t):
            if len(t['trackers']) < 1:
                return (False, 'Torrent has no trackers: %s' % t['name'])
            elif t['status'].STOPPED in t['status']:
                return (False, 'Not announcing inactive torrent: %s' % t['name'])
            elif t['time-manual-announce-allowed'] == 0:
                return (False, 'Manual announce not allowed')
            elif t['time-manual-announce-allowed'] > time.time():
                return (False, ('Manual announce not allowed until %s (in %s): %r' %
                                (t['time-manual-announce-allowed'],
                                 t['time-manual-announce-allowed'].timedelta, t['name'])))
            else:
                return (True, 'Announcing: %s' % t['name'])

        return await self._torrent_action(self.rpc.torrent_reannounce, torrents,
                                          check=check, check_keys=('status', 'trackers',
                                                                   'time-manual-announce-allowed'))

    async def set_sequential(self, torrents, enabled, from_piece=0):
        """
        Enable or disable sequential downloading for torrents

        torrents:   See `torrents` method
        enabled:    Whether to download pieces in order
        from_piece: Piece to start downloading from; ignored unless `enabled`

        Return Response with the following properties:
            torrents: Tuple of Torrents with the keys 'id' and 'name'
            success:  True if the new mode was applied to at least one torrent
            msgs:     List of info messages
            errors:   List of error messages
        """
        if not await self._daemon_supports(SEQUENTIAL_SEMVER):
            return Response(success=False, torrents=(), errors=(SEQUENTIAL_UNSUPPORTED,))

        if enabled:
            method_args = {'sequential_download': True,
                           'sequential_download_from_piece': from_piece}
        else:
            # Leave the starting piece alone so the daemon remembers it
            method_args = {'sequential_download': False}

        response = await self._torrent_action(self.rpc.torrent_set, torrents,
                                              method_args=method_args)
        if not response.success:
            return response
        else:
            msgs = list(response.msgs)
            msgs.extend(_sequential_msg(t['name'], enabled, from_piece)
                        for t in response.torrents)
            return Response(success=True, torrents=response.torrents,
                            msgs=msgs, errors=response.errors)

    async def toggle_sequential(self, torrents, from_piece=0):
        """
        Enable sequential downloading for torrents that don't use it and vice versa

        torrents:   See `torrents` method
        from_piece: Piece to start downloading from for torrents that are
                    switched on

        Return Response with the following properties:
            torrents: Tuple of Torrents with the keys 'id' and 'name'
            success:  True if the new mode was applied to at least one torrent
            msgs:     List of info messages
            errors:   List of error messages
        """
        if not await self._daemon_supports(SEQUENTIAL_SEMVER):
            return Response(success=False, torrents=(), errors=(SEQUENTIAL_UNSUPPORTED,))

        response = await self.torrents(torrents, keys=('id', 'name', 'sequential'))
        if not response.success:
            return Response(success=False, torrents=(), errors=response.errors)

        # Group torrents by their new mode so we send one request per mode
        # instead of one per torrent
        groups = {True: [], False: []}
        for t in response.torrents:
            groups[not t['sequential']].append(t['id'])

        success = False
        tlist = []
        msgs = list(response.msgs)
        errors = list(response.errors)
        for enabled,ids in groups.items():
            if not ids:
                continue
            subresponse = await self.set_sequential(tuple(ids), enabled, from_piece)
            msgs.extend(subresponse.msgs)
            errors.extend(subresponse.errors)
            if subresponse.success:
                success = True
                tlist.extend(subresponse.torrents)

        return Response(success=success, torrents=tuple(tlist), msgs=msgs, errors=errors)

    label_manage_mode = Enum('label_manage_mode', 'ADD SET REMOVE')

    async def labels_add(self, torrents, labels):
        """
        Add labels(s) to torrents

        See '_labels_manage' method
        """
        return await self._labels_manage(torrents, labels, self.label_manage_mode.ADD)

    async def labels_remove(self, torrents, labels):
        """
        Add labels(s) to torrents

        See '_labels_manage' method
        """
        return await self._labels_manage(torrents, labels,
                                         self.label_manage_mode.REMOVE)

    async def labels_set(self, torrents, labels):
        """
        Add labels(s) to torrents

        See '_labels_manage' method
        """
        return await self._labels_manage(torrents, labels, self.label_manage_mode.SET)

    async def labels_clear(self, torrents):
        """
        Clear labels(s) from torrents

        torrents: See `torrents` method

        Return Response with the following properties:
            torrents: Tuple of Torrents with the keys 'id' and 'name'
            success:  True if all RPC requests returned successfully
            msgs:     List of info messages
            errors:   List of error messages
        """
        msgs = []
        args = {'labels': []}
        response = await self._torrent_action(self.rpc.torrent_set, torrents, method_args=args)
        if not response.success:
            return Response(success=False, torrents=(), msgs=[], errors=response.errors)
        else:
            for t in response.torrents:
                msgs.append('%s: Cleared labels' % t['name'])
            return Response(success=True, torrents=response.torrents,
                            msgs=msgs, errors=[])

    async def _labels_manage(self, torrents, labels, mode):
        """
        Set/add/remove torrent labels(s)

        torrents: See `torrents` method
        labels:     Iterable of labels
        mode:       set/add/remove

        Return Response with the following properties:
            torrents: Tuple of Torrents with the keys 'id', 'name' and 'labels'
            success:  True if any labels were added/removed/set, False if no labels were
                      added or if new label lists could not be retrieved
            msgs:     List of info messages
            errors:   List of error messages
        """
        if not labels:
            return Response(success=False, torrents=(), errors=('No labels given',))
        labels = set(labels)

        # Transmission only allows *setting* the label list, so first we get
        # any existing labels
        response = await self.torrents(torrents, keys=('id', 'name', 'labels',))
        if not response.success:
            return Response(success=False, torrents=(), errors=response.errors)

        # Map torrent IDs to that torrent's current labels
        tor_dict = {t['id']:t for t in response.torrents}
        set_funcs = {
            self.label_manage_mode.ADD: lambda x, y: x.union(y),
            self.label_manage_mode.REMOVE: lambda x, y: x.difference(y),
            self.label_manage_mode.SET: lambda x, y: y,
        }
        label_dict = {
            t['id']: frozenset(set_funcs[mode](t['labels'], labels))
            for t in response.torrents
        }
        # Collating by label set reduces the number of requests we need to send
        # to one per label set
        inv_label_dict = {}
        for tid, ls in label_dict.items():
            inv_label_dict.setdefault(ls, []).append(tid)

        # Add/remove/set labels
        modded_any = False
        msgs = []
        errors = []
        verbs = {
            self.label_manage_mode.ADD: 'Adding',
            self.label_manage_mode.REMOVE: 'Removing',
            self.label_manage_mode.SET: 'Setting',
        }
        for ls, tids in inv_label_dict.items():
            args = {'labels': list(ls)}
            response = await self._torrent_action(self.rpc.torrent_set, tids, method_args=args)
            if not response.success:
                errors.extend(response.errors)
                continue
            for t in tids:
                if mode == self.label_manage_mode.ADD:
                    mod_labels = labels.difference(tor_dict[t]['labels'])
                elif mode == self.label_manage_mode.REMOVE:
                    mod_labels = tor_dict[t]['labels'].intersection(labels)
                elif mode == self.label_manage_mode.SET:
                    mod_labels = tor_dict[t]['labels'].symmetric_difference(labels)
                if mod_labels:
                    if mode == self.label_manage_mode.SET:
                        mod_labels = labels
                    msgs.append('%s: %s labels: %s' % (
                        tor_dict[t]['name'], verbs[mode], ', '.join(mod_labels))
                    )
                    modded_any = True

        response = await self.torrents(torrents, keys=('id', 'name', 'labels',))
        if not modded_any:
            errors.append('No labels were changed')
        if not response.success:
            errors.append('Failed to read new labels from transmission')

        return Response(success=response.success and modded_any,
                        torrents=response.torrents, msgs=msgs, errors=errors)
