"""Consensus-height tracking across peers (mixin)."""
from essentials import most_common_dict, percentage_in


class PeersConsensusMixin:
    __slots__ = ()

    @property
    def consensus_most_common(self):
        """Consensus vote"""
        try:
            with self.peers_lock:                      # most_common_dict iterates the live opinion dict
                return most_common_dict(self.peer_opinion_dict)
        except:
            return 0

    @property
    def consensus_max(self):
        try:
            with self.peers_lock:
                return max(self.peer_opinion_dict.values())
        except:
            return 0

    @property
    def consensus_size(self):
        """Number of nodes in consensus"""
        return len(self.peer_opinion_dict)

    def _consensus_recompute(self):
        """Re-derive ``consensus`` (the most common height) and ``consensus_percentage`` (the share of ALL peer
        opinions that agree with it) from the opinion dict. Caller holds ``peers_lock``. No opinions left ->
        None / 0: a stale agreement must not keep authorizing a deep rollback (essentials.rollback_allowed)."""
        if self.peer_opinion_dict:
            self.consensus = most_common_dict(self.peer_opinion_dict)
            self.consensus_percentage = percentage_in(self.consensus, self.peer_opinion_dict.values())
        else:
            self.consensus = None
            self.consensus_percentage = 0

    def consensus_add(self, peer_ip, consensus_blockheight, sdef, last_block):
        """Record ``peer_ip``'s claimed height, on behalf of the connection ``sdef``. A claim far above the others
        is NOT punished: the sender may simply be ahead (we and the rest may be stuck). A height nobody can back
        is dealt with where it is measured — fork_resolution's possession probes and the digester."""
        # Optimization: Early exit for too old blocks
        too_old = last_block - 720

        if peer_ip not in self.peer_opinion_dict and consensus_blockheight < too_old:
            self.app_log.warning(f"{peer_ip} received block too old ({consensus_blockheight}) for consensus")
            return

        try:
            self.app_log.info(f"Updating {peer_ip} in consensus")
            # Lock the write + the tallies that iterate the dict, so a concurrent consensus_add/
            # consensus_remove from another peer thread can't resize it mid-iteration.
            with self.peers_lock:
                self.peer_opinion_dict[peer_ip] = consensus_blockheight
                self._opinion_owner[peer_ip] = sdef
                self._consensus_recompute()
        except Exception as e:
            self.app_log.warning(f"consensus_add failed for {peer_ip}: {type(e).__name__}: {e}")
            raise

    def consensus_remove(self, peer_ip, sdef=None):
        """Forget ``peer_ip``'s height. A closing connection passes its socket as ``sdef``: the opinion stays if
        another connection to the same peer recorded it last."""
        with self.peers_lock:
            if sdef is not None and self._opinion_owner.get(peer_ip) is not sdef:
                return
            self._opinion_owner.pop(peer_ip, None)
            if peer_ip in self.peer_opinion_dict:
                self.app_log.info(f"Will remove {peer_ip} from consensus pool")
                self.peer_opinion_dict.pop(peer_ip)
                self._consensus_recompute()
