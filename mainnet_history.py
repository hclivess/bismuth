"""The money rules of early mainnet, read off the canonical chain.

A block's hash covers neither the fee nor the reward column, and both rules changed several times before
height 700000. A node that replays the chain from genesis has to charge and pay what was charged and paid
then, or every balance derived from it is off. Used below ``FEE_RULES_END`` on mainnet only; from there on
essentials.fee_calculate and digest.calculate_mining_reward are what the chain followed.
Checked against every mainnet block from 2 to 1452000.
"""
from decimal import Decimal

import bismuth_serialize
import essentials
import validation_exceptions
from digest_tx import quantize_eight, quantize_two

AMOUNT_FEE_END = 296028     # below it a transfer also paid 1/1000 of its amount
FEE_RULES_END = 700000
FEES_CREDITED_FROM = 17     # before it the miner was paid the bare reward, without the block's fees
REWARD_RULES_END = 1200000  # the last height paid by the schedule below
# The first block whose difficulty was recorded, and that difficulty. The controller in difficulty.py builds on
# the previous record and reproduces every one after this; the blocks before it followed rules long gone.
FIRST_DIFFICULTY_HEIGHT = 251775
FIRST_DIFFICULTY = Decimal("84.2504919839394")
# The recorded difficulty of the newest hardcoded checkpoint: with it a snapshot's records above that checkpoint can
# be recomputed (snapshot_p2p). Add one with every checkpoint added to validation_exceptions.
CHECKPOINT_DIFFICULTY = {4800000: Decimal("87.8633463147")}

# Blocks whose canonical order (the one their hash is computed over, coinbase last) is the reverse of the order
# the network's ledgers store and serve them in.
REVERSED_BLOCKS = frozenset((
    8242, 9487, 9786, 204434, 204453, 204456, 204503, 204505, 204522, 204581, 204649, 204718, 204790,
    204860, 204932, 204999, 205066, 205140, 205157, 205205, 205274, 205275, 205344, 205415, 205487, 205503,
    205556, 205629, 205633, 205704))

# height:index:fee of the transactions that paid anything else than ``fee`` computes, index in canonical order:
# the first 80000 blocks had fees that followed the difficulty, then a flag in `operation` cost 0.1 and later 1,
# and tokens and aliases were tried out before their prices settled.
_ODD_FEES = """
    5:0:1 12:0:1 12:1:1 13:0:1 13:1:1 13:2:1 13:3:1 13:4:1 13:5:1 13:6:1 14:0:1 14:1:1 14:2:1 14:3:1 16:0:1
    109:0:1.11794956 115:0:1.11981357 123:0:1.11067946 131:0:0.11521136 142:0:1.12453765 167:0:0.14808014
    209:0:0.17045939 227:0:1.16504918 254:0:1.21767049 294:0:1.18193065 426:0:1.29022521 453:0:1.39850163
    453:1:0.2272056 609:0:1.29484609 655:0:1.26582312 658:0:1.26829792 727:0:1.31891823 729:0:1.31687686
    729:1:1.30041758 730:0:1.36900369 779:0:1.27978289 828:0:0.31209038 867:0:1.32219609 1119:0:1.38771712
    1341:0:0.54194667 2919:0:1.93861461 4580:0:0.64846638 5063:0:0.74760766 5176:0:1.74117996
    6374:0:5.89476259 6957:0:0.77243936 8242:0:1.69993701 9487:0:0.69132389 9786:0:0.7930843
    10031:0:0.14786775 10125:0:2.65392781 10252:0:0.89405454 10332:0:0.63771443 12580:0:0.09342127
    13424:0:0.94849663 13490:0:1.8594273 13490:1:1.71614896 13492:0:1.77525298 13492:1:1.74337518
    13492:2:1.71379606 13492:3:1.68804862 13493:0:1.77556818 13493:1:1.69664065 14933:0:1.99393698
    16597:0:1.78474457 17080:0:1.89976606 17492:0:1.62254871 22620:0:1.14416476 22696:0:0.68008705
    22928:0:2.30733734 23096:0:1.46370023 23229:0:0.66348195 23449:0:0.44230174 23542:0:0.72332731
    23719:0:0.69094175 23804:0:0.69876319 23937:0:0.60295448 24018:0:0.53307746 24055:0:0.48721072
    24108:0:0.48586143 24183:0:0.55114638 24242:0:0.53648069 26722:0:1.49862877 27258:0:0.82966896
    27298:0:0.53490238 30440:0:0.94894667 32127:0:0.71164247 32128:0:0.67531064 36718:0:0.52211142
    37087:0:0.43248854 37108:0:0.41718815 37732:0:0.55157198 37898:0:0.39630642 37898:1:0.4884482
    38083:0:0.38500038 44281:0:0.17979144 44857:0:0.37827205 49633:0:0.47198754 49935:0:0.3485778
    50042:0:0.4065867 50105:0:0.3803583 50181:0:0.39125161 50257:0:0.39731416 50325:0:0.58517175
    52233:0:0.42631198 52239:0:0.37119525 52282:0:0.41960389 52308:0:0.55822262 52393:0:1.23716442
    62507:0:0.19425019 70094:0:0.02022731 71835:0:0.01639893 71835:1:0.30672024 71835:2:0.57204965
    71851:0:0.08034387 71863:0:0.07694557 71886:0:0.01170801 71935:0:0.10120945 71935:1:0.09987516
    71936:0:0.1005207 71936:1:0.09994703 71937:0:0.09644876 71938:0:0.1021221 71938:1:0.1015744
    71938:2:0.10017932 71939:0:0.09730371 71944:0:0.09659129 72110:0:0.1047252 72673:0:0.12895572
    72680:0:0.12400179 72685:0:0.11743292 72957:0:0.11451081 73330:0:0.1127472 73644:0:0.10660867
    73702:0:0.13925055 73732:0:0.11760693 73848:0:0.12124298 74017:0:0.11712894 74271:0:0.1081853
    74295:0:0.1094511 75154:0:0.10642147 75585:0:0.1233 77147:0:0.12237356 77188:0:0.12280185
    77448:0:0.12663518 77652:0:0.10809175 77748:0:0.11496103 77936:0:0.13141813 78204:0:0.10572389
    78487:0:0.12402332 78677:0:0.10938884 78908:0:0.03268006 79132:0:0.11713031 79180:0:0.10917507
    79336:0:0.11651617 79342:0:0.10397604 79391:0:0.11133998 80090:0:0.51204 92175:9:0.11012
    92175:10:0.11011 97030:0:0.11014 98298:0:0.11012 99735:0:0.11016 105416:0:0.11012 120223:0:0.11016
    122057:0:0.1101 123625:0:0.11011 124092:0:0.11016 129433:0:0.11011 129478:0:0.11017 132446:0:0.11104
    132453:0:0.21004 132711:0:0.11022 132980:1:0.13003 133069:0:0.56003 133852:0:0.11025 139046:0:0.0101
    147146:0:0.11014 148708:0:0.11015 151341:0:0.1102 154346:0:0.11014 154557:0:0.11014 157417:0:0.11018
    162344:0:0.11013 172548:0:0.11022 183183:0:0.1101 186130:0:0.11014 186130:1:0.11014 186130:2:0.11015
    186130:3:0.11013 186130:4:0.11013 186131:0:0.11012 186131:1:0.1101 186131:2:0.11011 186131:3:0.11011
    186131:4:0.11019 186131:5:0.1101 196291:0:0.11015 197397:0:0.11012 202814:0:0.11011 202969:0:0.11021
    207917:0:0.11014 220219:0:0.11023 232113:12:0.11026 275527:0:0.11008 277723:0:0.11014 277777:0:0.1101
    284264:0:0.111 284272:0:0.111 284272:1:0.111 284273:0:0.111 284279:26:0.115 296103:0:1.01008
    330592:0:1.01016 330631:0:1.01016 339291:0:1.01016 339741:0:0.01012 354044:0:1.01016 354044:1:1.0102
    379784:0:10.01018 410919:0:10.01023 439682:0:10.01017 630198:0:10.01024 681437:0:0.01018 684750:0:0.0101
    684750:1:0.0101 684754:3:0.01011 684754:4:0.01008 689671:0:0.01011 689675:0:0.01011 689677:0:0.01011
    689677:1:0.01011 689680:1:0.01016 689723:0:0.0101 689724:0:0.01015 689738:0:0.01011 689739:0:0.0101
    689739:1:0.01011 689739:2:0.01009 692704:1:0.01007
"""
ODD_FEES = {(int(h), int(i)): Decimal(f) for h, i, f in (e.split(":") for e in _ODD_FEES.split())}


def fee(height, index, amount, openfield, operation) -> Decimal:
    """The fee the ``index``-th transaction of mainnet block ``height`` paid (``height`` < FEE_RULES_END)."""
    odd = ODD_FEES.get((height, index))
    if odd is not None:
        return quantize_eight(odd)
    paid = essentials.fee_calculate(openfield, operation, block=height)
    if height < AMOUNT_FEE_END:
        paid = float(paid) + float(amount) * 0.001   # in floats, like the nodes of the time: it decides ties
    return quantize_eight(paid)


def base_reward(height) -> Decimal:
    """What mainnet block ``height`` paid its miner besides the fees (``height`` <= REWARD_RULES_END)."""
    if height < 800000:
        return 15 - Decimal(height) / 1000000
    return 15 - Decimal(height) / 500000 - Decimal("0.8")


def canonical_order(height, block, prev_hash):
    """``block`` (wire transactions) in canonical order: reversed if it is one of REVERSED_BLOCKS and arrives the
    way ledgers store it. Recognized by the hash, so nothing but the known block is ever touched."""
    if height not in REVERSED_BLOCKS:
        return block
    flipped = block[::-1]
    rows = [("%.2f" % quantize_two(t[0]), str(t[1]), str(t[2]), "%.8f" % quantize_eight(t[3]),
             str(t[4]), str(t[5]), str(t[6]), str(t[7])) for t in flipped]
    computed = bismuth_serialize.block_hash_at(height, None, rows, prev_hash)
    return flipped if computed == validation_exceptions.MAINNET_HASH_QUIRKS[height][1] else block
