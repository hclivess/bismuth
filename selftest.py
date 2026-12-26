"""
``BISMUTH_SELFTEST=1``: check that this copy of the program is complete, then exit (0 when it is). Used on the
packaged builds, where a module or library that was left out shows only when it is needed: every signature scheme
signs and verifies a transaction under the rules before and after hf2, in a child process like the one a ledger
snapshot is built in.
"""
import sys

import hd_wallet
import plugins
import snapshot_p2p
from polysign.signer import SignerType
from polysign.signerfactory import SignerFactory, require_all_signers, signer_for_type


def signatures(progress):
    """The names of the schemes that signed and verified."""
    require_all_signers()
    checked = []
    for kind in SignerType:
        if kind in (SignerType.NONE, SignerType.RSA):      # RSA is the node's own wallet: every run uses it
            continue
        progress(kind.name)
        signer = signer_for_type(kind)()
        signer.from_seed("bismuth selftest")
        for post_fork in (False, True):
            tx = hd_wallet.sign_transaction(signer, "1700000000.00", signer.address(), signer.address(), "1",
                                            "selftest", kind.name, post_fork=post_fork)
            SignerFactory.verify_tx_signature(post_fork, *tx[:4], *tx[6:8], *tx[4:6])
        checked.append(kind.name)
    return checked


def run():
    checked = snapshot_p2p._isolated(signatures)
    folder = plugins.PluginManager.resolve_plugin_folder("./plugins")
    print("selftest: signature schemes", ", ".join(checked))
    print("selftest: plugins in", folder)
    sys.stdout.flush()
