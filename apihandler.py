"""
API Command handler module for Bismuth nodes
@EggPoolNet
Needed for Json-RPC server or other third party interaction

The ``api_*`` command surface is split across domain mixins (blocks / address / transactions) that are
recombined here; this module keeps the dispatcher and the small control commands. ``dispatch`` resolves
``getattr(self, method)`` over the full composed class, so every mixin method is reachable by name.
"""
import threading

import connections
import mempool as mp
from apihandler_blocks import BlockApiMixin
from apihandler_address import AddressApiMixin
from apihandler_tx import TxApiMixin

__version__ = "0.0.9"


# The config keys api_getconfig may answer with: public facts about the network, the ports and the services.
# An explicit list, so a key added to options.py stays private until it is listed here. Never list paths, IP
# lists (allowed / whitelist / banlist / mempool_allowed), upstream peers or tor details.
PUBLIC_CONFIG_KEYS = (
    "port", "testnet", "regnet", "heavy", "version", "version_allow", "rollback_depth", "accept_peers",
    "egress", "reveal_address", "mandatory_message", "ledger_integer_amounts",
    "rest_api", "rest_api_port", "rest_api_write", "rest_api_proxy", "rest_api_geo", "rest_api_market",
    "snapshot_serve", "fork_resolution", "fork_signal", "fork_window", "fork_boundary", "fork_bury",
)


class ApiHandler(BlockApiMixin, AddressApiMixin, TxApiMixin):
    """
    The API commands manager. Extra commands, not needed for node communication, but for third party tools.
    Handles all commands prefixed by "api_".
    It's called from client threads, so it has to be thread safe.
    """

    __slots__ = ('app_log', 'config', 'node', 'callback_lock', 'callbacks')

    def __init__(self, app_log, config=None, node=None):
        self.app_log = app_log
        self.config = config
        self.node = node          # node.ledger (the LMDB BlockStore), fork_height, mempool
        # Avoid mixing answers to commands with callbacks
        self.callback_lock = threading.Lock()
        # list of sockets that asked for a callback (new block notification)
        # Not used yet.
        self.callbacks = []

    def dispatch(self, method, socket_handler, db_handler, peers):
        """
        Routes the call to the right method
        :return:
        """
        # Easier to ask forgiveness than ask permission
        try:
            """
            All API methods share the same interface. Not storing in properties since it has to be thread safe.
            This is not pretty, this will evolve with more modular code.
            Primary goal is to limit the changes in node.py code and allow more flexibility in this class, like some plugin.
            """
            result = getattr(self, method)(socket_handler, db_handler, peers)
            return result
        except AttributeError:
            # raise
            self.app_log.warning(f"API Method <{method}> does not exist.")
            return False

    def api_mempool(self, socket_handler, db_handler, peers):
        """
        Returns all the TX from mempool
        :param socket_handler:
        :param db_handler:
        :param peers:
        :return: list of mempool tx
        """
        txs = mp.MEMPOOL.transactions()
        connections.send(socket_handler, txs)

    def api_getconfig(self, socket_handler, db_handler, peers):
        """
        Returns the public part of the configuration (PUBLIC_CONFIG_KEYS)
        :param socket_handler:
        :param db_handler:
        :param peers:
        :return: dict of node configuration options
        """
        connections.send(socket_handler, {key: getattr(self.config, key) for key in PUBLIC_CONFIG_KEYS
                                          if hasattr(self.config, key)})

    def api_clearmempool(self, socket_handler, db_handler, peers):
        """
        Empty the current mempool
        :param socket_handler:
        :param db_handler:
        :param peers:
        :return: 'ok' (or 'not allowed' for a peer that is not whitelisted)
        """
        # State-changing: the generic api_ gate in node.py is the 'allowed' list, which ships with "any"
        # (every peer may call read-only api_* commands) — so wiping the mempool additionally requires a
        # whitelisted peer (localhost is always whitelisted), like the socket 'stop'/'addpeers' commands.
        try:
            peer_ip = peers.inbound_peer_ip(socket_handler)
        except Exception:
            peer_ip = ""
        if peers is None or not peers.is_whitelisted(peer_ip):
            self.app_log.warning(f"api_clearmempool refused for non-whitelisted peer {peer_ip}")
            connections.send(socket_handler, 'not allowed')
            return
        mp.MEMPOOL.clear()
        connections.send(socket_handler, 'ok')

    def api_ping(self, socket_handler, db_handler, peers):
        """
        Void, just to allow the client to keep the socket open (avoids timeout)
        :param socket_handler:
        :param db_handler:
        :param peers:
        :return: 'api_pong'
        """
        connections.send(socket_handler, 'api_pong')

    def api_getpeerinfo(self, socket_handler, db_handler, peers):
        """
        Returns a list of connected peers
        See https://bitcoin.org/en/developer-reference#getpeerinfo
        To be adjusted
        :return: list(dict)
        """
        print('api_getpeerinfo')
        # TODO: Get what we can from peers, more will come when connections and connection stats will be modular, too.
        try:
            # peers.consensus is a block HEIGHT (int/None), not iterable — enumerate the actual
            # peer opinion map so the endpoint returns real peer addresses instead of always raising.
            # Snapshot the opinion map under the peers lock before enumerating — a peer thread resizing
            # it mid-iteration would otherwise raise "dictionary changed size during iteration".
            _lock = getattr(peers, "peers_lock", None)
            if _lock is not None:
                with _lock:
                    _opinion_ips = list(peers.peer_opinion_dict)
            else:
                _opinion_ips = list(peers.peer_opinion_dict)
            info = [{'id': idx, 'addr': ip, 'inbound': True}
                    for idx, ip in enumerate(_opinion_ips)]
            # TODO: peers will keep track of extra info, like port, last time, block_height aso.
            # TODO: add outbound connection
            connections.send(socket_handler, info)
        except Exception as e:
            self.app_log.warning(e)
            # Fixed-length wire protocol: always reply so the client is not left blocking.
            connections.send(socket_handler, [])
