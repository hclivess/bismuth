"""Peer access control: bans, weighted warnings, whitelist, and mainnet-version gating (mixin)."""


# Identity given to every inbound peer that arrived through our onion service. tor forwards those from
# 127.0.0.1, so their socket address would pass every localhost/whitelist check (stop, mpclear, addpeers...).
# Not an IP: never whitelisted, never dialled back.
ONION_PEER = "onion"


class PeersAccessMixin:
    __slots__ = ()

    def inbound_peer_ip(self, sock):
        """The peer identity for an inbound socket: its IP, or ONION_PEER when it came in on the dedicated
        loopback port the onion service forwards to (node.tor_onion_target_port, see tor_manager)."""
        ip = sock.getpeername()[0]
        onion_port = getattr(getattr(self, "node", None), "tor_onion_target_port", None)
        if onion_port and sock.getsockname()[1] == onion_port:
            return ONION_PEER
        return ip

    def store_mainnet(self, ip, version):
        """Stores the mainnet version of a peer. Can't change unless reconnects"""
        with self.peers_lock:
            self.ip_to_mainnet[ip] = version

    def forget_mainnet(self, ip):
        """Peers disconnected, forget his mainnet version"""
        with self.peers_lock:
            self.ip_to_mainnet.pop(ip, None)

    def version_allowed(self, ip, version_allow):
        """
        If we don't know the version for this ip, allow.
        If we know, check
        """
        if ip not in self.ip_to_mainnet:
            return True
        return self.ip_to_mainnet[ip] in version_allow

    def unban(self, peer_ip):
        """Removes the peer_ip from the warning list"""
        with self.peers_lock:
            if peer_ip in self._warning_counts:  # Optimization: use Counter
                del self._warning_counts[peer_ip]
                # Also clean from warning_list for compatibility
                self.warning_list = [ip for ip in self.warning_list if ip != peer_ip]
                self.app_log.warning(f"Removed a warning for {peer_ip}")

    def warning(self, sdef, ip, reason, count):
        """Adds a weighted warning to a peer."""
        if ip not in self.whitelist:
            # read-modify-write of the warning counter + banlist under one lock: concurrent warnings for
            # the same ip must not lose a count or double-ban.
            with self.peers_lock:
                self._warning_counts[ip] += count       # Optimization: Use Counter instead of list
                for _ in range(count):                  # Maintain warning_list for compatibility
                    self.warning_list.append(ip)
                current_warnings = self._warning_counts[ip]
                banned = current_warnings >= self.ban_threshold and ip not in self.banlist
                if banned:
                    self.banlist.append(ip)
            self.app_log.warning(f"Added {count} warning(s) to {ip}: {reason} "
                               f"({current_warnings} / {self.ban_threshold})")
            if banned:
                self.app_log.warning(f"{ip} is banned: {reason}")
            return current_warnings >= self.ban_threshold

    def is_allowed(self, peer_ip, command=''):
        """Tells if the given peer is allowed for that command"""
        # Optimization: Early returns for common cases
        if command == 'block' and self.is_whitelisted(peer_ip):
            return True
        if command == 'portget':
            return True
        if command in ('stop', 'addpeers'):
            return peer_ip == '127.0.0.1'
        allowed = self._allowed_set()
        if command in ('keygen', 'keygenjson'):     # sends a private key in the clear: only to a named address
            return peer_ip == '127.0.0.1' or peer_ip in allowed
        return peer_ip in allowed or "any" in allowed

    def _allowed_set(self):
        """The `allowed` config (a comma-separated string, or a TOML list) as a set of exact entries.
        Membership must be per entry: a substring test on the raw string let 2.168.0.1 through when
        192.168.0.10 was allowed."""
        allowed = self.config.allowed
        if isinstance(allowed, str):
            allowed = allowed.split(",")
        return {str(item).strip() for item in (allowed or ())}

    def is_whitelisted(self, peer_ip, command=''):
        return peer_ip in self.whitelist or peer_ip == "127.0.0.1"

    def is_banned(self, peer_ip) -> bool:
        return peer_ip in self.banlist
