#!/usr/bin/env python3
"""Recompute the test vectors of PIP 5, "Deterministic Post-Quantum Wallets for P2MR".

Written from the text of that PIP and of PIP 4. It recomputes every value in test-vectors.json except ML-DSA key
generation: the ML-DSA public keys are taken from the file and only their size and hash are checked.

Usage: python3 derivation_check.py test-vectors.json [bip39-english.txt]

The optional second argument is the BIP 39 English word list, one word per line. With it, the mnemonic checksums are
checked as well. Python 3.8 or later, standard library only.

Copyright and related rights waived via CC0.
"""
import hashlib
import hmac
import json
import sys

SALT = b"pearl/pqwallet/derivation/v1"
INFO_LABEL = b"pearl/pqwallet/v1"


def sha256(b):
    return hashlib.sha256(b).digest()


def hmac256(key, msg):
    return hmac.new(key, msg, hashlib.sha256).digest()


def bip39_check(mnemonic, wordlist):
    words = mnemonic.split(" ")
    assert len(words) == 24, "24 words required"
    bits = "".join(format(wordlist.index(w), "011b") for w in words)
    entropy = int(bits[:256], 2).to_bytes(32, "big")
    assert format(sha256(entropy)[0], "08b") == bits[256:], "bad checksum"


def bip39_seed(mnemonic, passphrase=""):
    return hashlib.pbkdf2_hmac("sha512", mnemonic.encode(), b"mnemonic" + passphrase.encode(), 2048, 64)


def value(prk, net, branch, index, kind, length):
    info = INFO_LABEL + b"\x00" + net.to_bytes(4, "big") + bytes([branch]) + index.to_bytes(4, "big") + bytes([kind])
    assert length <= 32
    return hmac256(prk, info + b"\x01")[:length]  # HKDF-Expand, one block


# FXMSS key generation for scheme ID 5, from PIP 4.
FX_N, FX_C, FX_W, FX_ID = 17, 16, 256, 5


def fx_F(x):
    return sha256(x)[:FX_N]


def fx_pos(d, j):
    return bytes([d]) + j.to_bytes(8, "big")


def fx_A(d, j, t, i, s):
    return fx_pos(d, j) + bytes([t]) + bytes(4) + i.to_bytes(4, "big") + s.to_bytes(4, "big")


def fxmss_public_key(sk_seed, pk_seed, shape=0, D=31):
    P = pk_seed + bytes(56 - FX_N) + b"PRLPQS" + b"\x01" + bytes([FX_ID])
    assert len(P) == 64

    def leaf(d, j):
        tips = b""
        for i in range(FX_C):
            a = fx_pos(d, j) + bytes([21, shape, D]) + bytes(2) + i.to_bytes(4, "big") + bytes(4)
            x = fx_F(P + a + sk_seed)
            for s in range(FX_W - 1):
                x = fx_F(P + fx_A(d, j, 16, i, s) + x)
            tips += x
        return fx_F(P + fx_A(d, j, 17, 0, 0) + tips)

    # Unbalanced tree: ordinal q < D is the leaf (q+1, 1); ordinal D is the leaf (D, 0).
    node = leaf(D, 0)
    for d in range(D - 1, -1, -1):
        node = fx_F(P + fx_A(d, 0, 18, 0, 0) + node + leaf(d + 1, 1))
    return node + pk_seed


def tagged(tag, msg):
    t = sha256(tag.encode())
    return sha256(t + t + msg)


def compact_size(n):
    return bytes([n]) if n < 0xFD else b"\xfd" + n.to_bytes(2, "little")


def push(data):
    n = len(data)
    if n <= 75:
        return bytes([n]) + data
    if n <= 255:
        return b"\x4c" + bytes([n]) + data
    return b"\x4d" + n.to_bytes(2, "little") + data


def tap_leaf(script):
    return tagged("TapLeaf", b"\xc4" + compact_size(len(script)) + script)


def tap_branch(a, b):
    return tagged("TapBranch", min(a, b) + max(a, b))


CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


def bech32m(hrp, version, program):
    def polymod(values):
        gen = [0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3]
        chk = 1
        for v in values:
            b = chk >> 25
            chk = (chk & 0x1FFFFFF) << 5 ^ v
            for i in range(5):
                chk ^= gen[i] if (b >> i) & 1 else 0
        return chk

    acc = bits = 0
    data = [version]
    for byte in program:
        acc = (acc << 8) | byte
        bits += 8
        while bits >= 5:
            bits -= 5
            data.append((acc >> bits) & 31)
    if bits:
        data.append((acc << (5 - bits)) & 31)
    expand = [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]
    mod = polymod(expand + data + [0] * 6) ^ 0x2BC830A3
    return hrp + "1" + "".join(CHARSET[d] for d in data + [(mod >> 5 * (5 - i)) & 31 for i in range(6)])


def main(vector_path, wordlist_path):
    wordlist = None
    if wordlist_path:
        wordlist = open(wordlist_path).read().split()
        assert len(wordlist) == 2048, len(wordlist)
    doc = json.load(open(vector_path))
    checked = 0
    for vec in doc["vectors"]:
        if wordlist:
            bip39_check(vec["mnemonic"], wordlist)
        seed = bip39_seed(vec["mnemonic"], vec.get("passphrase", ""))
        assert seed.hex() == vec["seed"], "seed"
        prk = hmac256(SALT, seed)  # HKDF-Extract
        assert doc["hkdf_salt"].encode() == SALT and doc["hkdf_info_prefix"].encode() == INFO_LABEL
        assert prk.hex() == vec["prk"], "prk"
        for a in vec["addresses"]:
            net, branch, index = int(a["network_magic"], 16), a["branch"], a["index"]
            sk_seed = value(prk, net, branch, index, 1, 17)
            sk_prf = value(prk, net, branch, index, 2, 17)
            pk_seed = value(prk, net, branch, index, 3, 17)
            ml_seed = value(prk, net, branch, index, 4, 32)
            assert sk_seed.hex() == a["fxmss_sk_seed"] and sk_prf.hex() == a["fxmss_sk_prf"]
            assert pk_seed.hex() == a["fxmss_pk_seed"] and ml_seed.hex() == a["mldsa_seed"]

            fpk = fxmss_public_key(sk_seed, pk_seed)
            assert fpk.hex() == a["fxmss_public_key"], "fxmss public key"
            mpk = bytes.fromhex(a["mldsa_public_key"])
            assert len(mpk) == 1312 and sha256(mpk).hex() == a["mldsa_public_key_sha256"]

            script_f = push(fpk) + b"\x55\xac"
            script_m = push(mpk) + b"\x51\xac"
            assert (len(script_f), len(script_m)) == (37, 1317)
            assert script_f.hex() == a["leaf_script_f"]
            assert script_m.hex() == a["leaf_script_m"] and sha256(script_m).hex() == a["leaf_script_m_sha256"]
            h_f, h_m = tap_leaf(script_f), tap_leaf(script_m)
            root = tap_branch(h_f, h_m)
            assert (h_f.hex(), h_m.hex()) == (a["leaf_hash_f"], a["leaf_hash_m"])
            assert root.hex() == a["merkle_root"]
            assert (b"\xc5" + h_m).hex() == a["control_block_f"]
            assert (b"\xc5" + h_f).hex() == a["control_block_m"]
            assert (b"\x52\x20" + root).hex() == a["script_pubkey"]
            assert bech32m(a["hrp"], 2, root) == a["address"], "address"
            checked += 1
    print(f"ok: {checked} addresses match")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
