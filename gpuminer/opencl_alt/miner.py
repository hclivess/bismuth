"""Solo/pool GPU mining driver for Bismuth using the alternative OpenCL backend.

The runnable miner for the ``opencl_alt`` backend. It loads the miner config and
wallet keys, sets up the OpenCL devices (via ``clminer``), then loops: it asks
the local node for the latest block hash and difficulty, programs the GPU
kernels with the search key, collects candidate nonces from the result queue,
verifies each against the difficulty condition on the CPU, and on a hit builds
and RSA-signs the reward transaction plus current mempool and submits the block
-- to every peer node when solo mining, or to the pool (with an extra
full-difficulty broadcast) when pool mining. Standalone tool, separate from the
node and not covered by the test suite.
"""

import base64, hashlib, time, socks, keys, sys, connections, re, options, traceback
from Crypto.Signature import PKCS1_v1_5
from Crypto.Hash import SHA
from Crypto import Random
from multiprocessing import freeze_support

# OpenCL miner specific
import clminer
import numpy as np
import threading
opencl_timeout = 0
# OpenCL miner specific

# load config
config = options.Get()
config.read()
debug_level = config.debug_level_conf
port = config.port
genesis_conf = config.genesis_conf
verify_conf = config.verify_conf
thread_limit_conf = config.thread_limit_conf
rebuild_db_conf = config.rebuild_db_conf
debug_conf = config.debug_conf
node_ip_conf = config.node_ip_conf
purge_conf = config.purge_conf
pause_conf = config.pause_conf
ban_threshold = config.ban_threshold
tor_conf = config.tor_conf
debug_level_conf = config.debug_level_conf
allowed = config.allowed_conf
pool_ip_conf = config.pool_ip_conf
sync_conf = config.sync_conf
pool_percentage_conf = config.pool_percentage_conf
mining_threads_conf = config.mining_threads_conf
diff_recalc_conf = config.diff_recalc_conf
pool_conf = config.pool_conf
pool_address = config.pool_address_conf
version = config.version_conf

if "testnet" in version:
    port = 2829
    peerlist = "peers_test.txt"
else:
    peerlist = "peers.txt"


#OpenCL config
opencl_full_check = config.opencl_full_check_conf


# load config
def percentage(percent, whole):
    """Integer ``percent`` of ``whole`` (used to derive the pool share difficulty)."""
    return int((percent * whole) / 100)

def nodes_block_submit(block_send):
    """Broadcast a solved block to every node in the peer list, one thread per peer."""

    # connect to all nodes
    global peer_dict
    peer_dict = {}



    with open(peerlist) as f:
        for line in f:
            line = re.sub(r"[\)\(\:\n'\s]", "", line)
            peer_dict[line.split(",")[0]] = line.split(",")[1]

        def send_thread( k, v ):
            me = threading.local()
            me.peer_ip = k
            # app_log.info(HOST)
            me.peer_port = int(v)
            # app_log.info(PORT)
            # connect to all nodes

            try:
                me.s_peer = socks.socksocket()
                me.s_peer.settimeout(0.8)
                if tor_conf == 1:
                    me.s_peer.setproxy(socks.PROXY_TYPE_SOCKS5, "127.0.0.1", 9050)
                me.s_peer.connect((me.peer_ip, int(me.peer_port)))  # connect to node in peerlist
                print("Connected")

                print("Miner: Proceeding to submit mined block to node")

                connections.send(me.s_peer, "block", 10)
                connections.send(me.s_peer, block_send, 10)

                print("Miner: Block submitted to node {}".format(me.peer_ip))
            except Exception as e:
                print("Miner: Could not submit block to node {} because {}".format(me.peer_ip, e))
                pass

                # submit mined block to node

        for k, v in peer_dict.items():
            threading.Thread( target=send_thread, args=(k, v, ) ).start()

def check_uptodate(interval):
    """Block until the node's newest block (its last coinbase, via the ``blocklast`` command) is within
    ``interval`` seconds of now."""
    while sync_conf == 1:
        try:
            s_node = socks.socksocket()
            s_node.settimeout(10)
            if tor_conf == 1:
                s_node.setproxy(socks.PROXY_TYPE_SOCKS5, "127.0.0.1", 9050)
            s_node.connect((node_ip_conf, int(port)))
            try:
                connections.send(s_node, "blocklast", 10)
                timestamp_last_block = connections.receive(s_node, 10)[1]
            finally:
                s_node.close()
        except Exception as e:
            print("Could not query the node for its last block ({}), retrying".format(e))
            time.sleep(5)
            continue
        last_block_ago = time.time() - float(timestamp_last_block)

        if last_block_ago > interval:
            print("Local blockchain is {:,.2f} minutes behind ({:,.2f} seconds), waiting for sync to complete".format(int(last_block_ago) / 60, last_block_ago))
            time.sleep(5)
        else:
            break


def bin_convert(string):
    """Convert a hex string to its binary-digit string representation."""
    return ''.join(format(ord(x), '8b').replace(' ', '0') for x in string)


def miner(privatekey_readable, public_key_hashed, address, miners, resultQueue):
    """Main mining loop: drive the GPUs, verify candidate nonces, sign and submit solved blocks."""
    from Crypto.PublicKey import RSA
    Random.atfork()
    key = RSA.importKey(privatekey_readable)
    rndfile = Random.new()
    tries = 0
    firstrun = True
    begin = time.time()

    if pool_conf == 1:
        #do not use pools public key to sign, signature will be invalid

        self_address = address
        address = pool_address

        #ask for diff percentage
        s_pool = socks.socksocket()
        s_pool.settimeout(0.3)
        if tor_conf == 1:
            s_pool.setproxy(socks.PROXY_TYPE_SOCKS5, "127.0.0.1", 9050)
        s_pool.connect((pool_ip_conf, 8525))  # connect to pool
        print("Connected")

        print("Miner: Asking pool for share qualification difficulty requirement")
        connections.send(s_pool, "diffp", 10)
        pool_diff_percentage = int(connections.receive(s_pool, 10))
        print("Miner: Received pool for share qualification difficulty requirement: {}%".format(pool_diff_percentage))
        s_pool.close()
        #ask for diff percentage

    q = 0

    # OpenCL Hash parameters
    for m in miners:
        m.setHeader( address.encode('utf-8') )
    db_block_hash = ""
    diff = 0
    old_hashes = []
    # OpenCL Hash parameters

    start = time.time()
    while True:
        try:
            # OpenCL Hash parameters
            old_diff = diff
            old_db = db_block_hash
            # OpenCL Hash parameters

            # calculate new hash
            nonces = 0
            # calculate difficulty
            s_node = socks.socksocket()
            if tor_conf == 1:
                s_node.setproxy(socks.PROXY_TYPE_SOCKS5, "127.0.0.1", 9050)
            s_node.connect((node_ip_conf, int(port)))  # connect to local node

            connections.send(s_node, "blocklast", 10)
            blocklast = connections.receive(s_node, 10)
            db_block_hash = blocklast[7]

            connections.send(s_node, "diffget", 10)
            diff = connections.receive(s_node, 10)
            s_node.close()

            diff = int(diff[1])

            diff_real = int(diff)

            if pool_conf == 0:
                diff = int(diff)


            else:  # if pooled
                diff_pool = diff_real
                diff = percentage(pool_diff_percentage, diff_real)

                if diff > diff_pool:
                    diff = diff_pool

            mining_condition = bin_convert(db_block_hash)[0:diff]

            # block_hash = hashlib.sha224(str(block_send) + db_block_hash).hexdigest()

            # OpenCL Hash parameters
            if old_db == db_block_hash:
                if old_diff > diff:
                    for hash in old_hashes:
                        resultQueue.pushCandidate( [hash, 0] )
            else:
                old_hashes = []

            if opencl_full_check == 1:
                searchKey = np.uint32( int( diff ) )
                print( "Difficulty: {}".format( searchKey ) )
            else:
                searchKey = np.uint32( int( db_block_hash[:8], 16 ) )
                print( "Search key: {:x}".format( searchKey ) )

            for m in miners:
                m.setTail( db_block_hash.encode('utf-8') )
                m.setKernelParams( searchKey )
                m.startMining()
            elapsed = 0
            # OpenCL Hash parameters

            while True:

                cand, onlist = resultQueue.getNextCandidate( opencl_timeout - elapsed )

                end = time.time()

                if cand is None:
                    print("Thread{} {} @ Update blockchain (timeout {} sec)".format(q, db_block_hash[:10], opencl_timeout ) )
                    break

                candidate = cand[ 0 ]
                old_hashes.append( candidate )
                q = cand[ 1 ]
                elapsed += (end - start)
                print("Thread{} {} @ {:,.4f} sec to find a candidate ({} waiting to process)".format(
                    q, db_block_hash[:10], end - start, onlist ) )
                start = time.time()

                nonce = candidate.tobytes('C').hex()
                #np.set_printoptions(formatter={'int':hex})
                #print( "(python) Nonce: {}".format( nonce ) )
                #seeder = db_block_hash.encode("utf-8")
                #print( "(python) Seeder: {}".format( seeder ) )
                #debug_hash = hashlib.sha224((address + nonce + db_block_hash).encode("utf-8")).hexdigest()
                #print( "(python) Hash            : {}".format( debug_hash ) )
                #print( "(python) mining_condition: {}".format( db_block_hash[0:int(diff/8)+1] ) )
                mining_hash = bin_convert(hashlib.sha224((address + nonce + db_block_hash).encode("utf-8")).hexdigest())
                tries = tries + 1

                if mining_condition in mining_hash:
                    tries = 0

                    print("Thread {} found a good block hash in {} cycles".format(q, tries))

                    # serialize txs

                    block_send = []
                    del block_send[:]  # empty
                    removal_signature = []
                    del removal_signature[:]  # empty

                    s_node = socks.socksocket()
                    if tor_conf == 1:
                        s_node.setproxy(socks.PROXY_TYPE_SOCKS5, "127.0.0.1", 9050)
                    s_node.connect((node_ip_conf, int(port)))  # connect to the config.toml node
                    connections.send(s_node, "mpget", 10)
                    data = connections.receive(s_node, 10)
                    s_node.close()

                    if data != "[]":
                        mempool = data

                        for mpdata in mempool:
                            transaction = (
                                str(mpdata[0]), str(mpdata[1][:56]), str(mpdata[2][:56]), '%.8f' % float(mpdata[3]), str(mpdata[4]), str(mpdata[5]), str(mpdata[6]),
                                str(mpdata[7]))  # create tuple
                            # print transaction
                            block_send.append(transaction)  # append tuple to list for each run
                            removal_signature.append(str(mpdata[4]))  # for removal after successful mining

                    # claim reward
                    block_timestamp = '%.2f' % time.time()
                    transaction_reward = (str(block_timestamp), str(address[:56]), str(address[:56]), '%.8f' % float(0), "0", str(nonce))  # only this part is signed!
                    # print transaction_reward

                    h = SHA.new(str(transaction_reward).encode("utf-8"))
                    signer = PKCS1_v1_5.new(key)
                    signature = signer.sign(h)
                    signature_enc = base64.b64encode(signature)

                    if signer.verify(h, signature) == True:
                        print("Signature valid")

                        block_send.append((str(block_timestamp), str(address[:56]), str(address[:56]), '%.8f' % float(0), str(signature_enc.decode("utf-8")), str(public_key_hashed), "0", str(nonce)))  # mining reward tx
                        print("Block to send: {}".format(block_send))

                        if not any(isinstance(el, list) for el in block_send):  # if it's not a list of lists (only the mining tx and no others)
                            new_list = []
                            new_list.append(block_send)
                            block_send = new_list  # make it a list of lists

                        #  claim reward
                        # include data

                        tries = 0

                        # submit mined block to node

                        if sync_conf == 1:
                            check_uptodate(300)

                        if pool_conf == 1:
                            mining_condition = bin_convert(db_block_hash)[0:diff_real]
                            if mining_condition in mining_hash:
                                print("Miner: Submitting block to all nodes, because it satisfies real difficulty too")
                                threading.Thread( target=nodes_block_submit, args=(block_send, ) ).start()

                            try:
                                s_pool = socks.socksocket()
                                s_pool.settimeout(0.3)
                                if tor_conf == 1:
                                    s_pool.setproxy(socks.PROXY_TYPE_SOCKS5, "127.0.0.1", 9050)
                                s_pool.connect((pool_ip_conf, 8525))  # connect to pool
                                print("Connected")

                                print("Miner: Proceeding to submit mined block to pool")

                                connections.send(s_pool, "block", 10)
                                connections.send(s_pool, self_address, 10)
                                connections.send(s_pool, block_send, 10)
                                s_pool.close()

                                print("Miner: Block submitted to pool")

                            except Exception as e:
                                print("Miner: Could not submit block to pool")
                                pass

                        if pool_conf == 0:
                            threading.Thread( target=nodes_block_submit, args=(block_send, ) ).start()
                    else:
                        print("Invalid signature")
            tries = 0

        except Exception as e:
            print(e)
            time.sleep(0.1)
            if debug_conf == 1:
                raise
            else:
                pass


if __name__ == '__main__':
    freeze_support()  # must be this line, dont move ahead

    (key, private_key_readable, public_key_readable, public_key_hashed, address) = keys.read()

    connected = 0
    while connected == 0:
        try:
            s_node = socks.socksocket()
            if tor_conf == 1:
                s_node.setproxy(socks.PROXY_TYPE_SOCKS5, "127.0.0.1", 9050)
            s_node.connect((node_ip_conf, int(port)))
            print("Connected")
            connected = 1
            s_node.close()
        except Exception as e:
            print(e)
            print("Miner: Please start your node for the block to be submitted or adjust mining ip in settings.")
            time.sleep(1)
    # verify connection
    if sync_conf == 1:
        check_uptodate(120)

    resultQueue = clminer.oclResultQueue()
    opcl = clminer.ocl()
    opcl.setupCL( resultQueue )
    opencl_timeout = opcl.getTimeout()

    miners = opcl.getMiners()

    try:
        miner( private_key_readable, public_key_hashed, address, miners, resultQueue )
    except KeyboardInterrupt:
        for m in miners:
            m.stopMining()
    except Exception:
            traceback.print_exc(file=sys.stdout)
    sys.exit(0)
