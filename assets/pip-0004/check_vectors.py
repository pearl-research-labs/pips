#!/usr/bin/env python3
"""Check the test vectors of PIP 4, "P2MR Leaf Version for new Post-Quantum Signatures".

Written from the text of that PIP, BIP 341, BIP 342 and BIP 360. It runs every leaf script with a small interpreter that
knows only the opcodes the vectors use. FXMSS keys and signatures are recomputed in full. ML-DSA signatures are verified
only when the path of an OpenSSL 3.5 or later binary is given; without it their sizes, messages and budgets are checked.

Usage: python3 check_vectors.py test-vectors.json [openssl]

Python 3.8 or later, standard library only. Copyright and related rights waived via CC0.
"""
import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile

LEAF_VERSION = 0xC4
MAX_ITEM = 8192
HASH_TYPES = {0x00, 0x01, 0x02, 0x03, 0x81, 0x82, 0x83}
# id: (public key size, raw signature size, cost, OID suffix)
ML_DSA = {1: (1312, 2420, 50, 17), 2: (1952, 3309, 100, 18), 3: (2592, 4627, 150, 19)}
# id: (n, g, r, c, S, u, cost)
FXMSS = {
    4: (16, 16, 4, 32, 240, 2, 50),
    5: (17, 16, 8, 16, 2840, 3, 150),
    6: (25, 24, 8, 24, 4020, 3, 250),
    7: (32, 32, 8, 32, 5160, 3, 350),
}


class Fail(Exception):
    pass


def require(ok, why):
    if not ok:
        raise Fail(why)


def sha256(b):
    return hashlib.sha256(b).digest()


def tagged(tag, msg):
    t = sha256(tag.encode())
    return sha256(t + t + msg)


def compact_size(n):
    if n < 0xFD:
        return bytes([n])
    if n <= 0xFFFF:
        return b"\xfd" + n.to_bytes(2, "little")
    return b"\xfe" + n.to_bytes(4, "little")


def var_bytes(b):
    return compact_size(len(b)) + b


def le(value, size):
    return value.to_bytes(size, "little")


# FXMSS


def be(value, size):
    return value.to_bytes(size, "big")


class Fx:
    def __init__(self, scheme, pk_seed):
        self.id = scheme
        self.n, self.g, self.r, self.c, self.S, self.u, _ = FXMSS[scheme]
        self.w = 2**self.r
        self.P = pk_seed + bytes(56 - self.n) + b"PRLPQS" + b"\x01" + be(scheme, 1)

    def F(self, x):
        return sha256(self.P + x)[: self.n]

    @staticmethod
    def pos(d, j):
        return be(d, 1) + be(j, 8)

    def A(self, d, j, t, i, s):
        return self.pos(d, j) + be(t, 1) + bytes(4) + be(i, 4) + be(s, 4)

    def digits(self, d, j, R, root, M, counter):
        inner = sha256(self.P + self.A(d, j, 19, 0, 0) + R + root + M)
        md = sha256(self.P + self.A(d, j, 20, 0, 0) + R + inner)
        return self.grind(d, j, md, counter)

    def grind(self, d, j, md, counter):
        z = sha256(self.P + self.pos(d, j) + be(22, 1) + md + bytes(6) + be(counter, 4))[: self.g]
        return list(z) if self.r == 8 else [half for b in z for half in (b >> 4, b & 15)]

    def advance(self, x, d, j, i, start, stop):
        for s in range(start, stop):
            x = self.F(self.A(d, j, 16, i, s) + x)
        return x

    def leaf(self, d, j, tips):
        return self.F(self.A(d, j, 17, 0, 0) + b"".join(tips))

    def parent(self, d, j, left, right):
        return self.F(self.A(d, j, 18, 0, 0) + left + right)


def fxmss_verify(scheme, public_key, M, raw):
    n, _, _, c, S, u, _ = FXMSS[scheme]
    require(len(raw) > 0, "empty raw signature")
    d = raw[-1]
    require(1 <= d <= 63, "depth")
    k = (min(d, 32) + 7) // 8
    require(len(raw) == n * (1 + c + d) + u + k + 1, "raw signature size")
    root, fx = public_key[:n], Fx(scheme, public_key[n:])
    fields, at = [], 0
    for size in (n, c * n, d * n, u, k):
        fields.append(raw[at : at + size])
        at += size
    R, values, siblings, counter, j = fields
    j = int.from_bytes(j, "big")
    require(j < 2 ** min(d, 32), "leaf index")
    digits = fx.digits(d, j, R, root, M, int.from_bytes(counter, "big"))
    require(sum(digits) == S, "digit sum")
    node = fx.leaf(d, j, [fx.advance(values[i * n : (i + 1) * n], d, j, i, digits[i], fx.w - 1) for i in range(c)])
    for level in range(len(siblings) // n):
        sibling = siblings[level * n : (level + 1) * n]
        pair = (node, sibling) if j % 2 == 0 else (sibling, node)
        d, j = d - 1, j // 2
        node = fx.parent(d, j, *pair)
    require(node == root, "root")


def fxmss_sign(signer, M):
    """Recompute the public key and the raw signature as in "FXMSS Signing"."""
    sk_seed, sk_prf, pk_seed = (bytes.fromhex(signer[name]) for name in ("sk_seed", "sk_prf", "pk_seed"))
    shape, D, q, scheme = signer["shape"], signer["max_depth"], signer["ordinal"], signer["id"]
    fx = Fx(scheme, pk_seed)

    def secret(d, j, i):
        a = fx.pos(d, j) + bytes([21, shape, D]) + bytes(2) + be(i, 4) + bytes(4)
        return fx.F(a + sk_seed)

    def place(ordinal):
        if shape == 1:
            return D, ordinal
        return (ordinal + 1, 1) if ordinal < D else (D, 0)

    nodes = {}
    for ordinal in range(2**D if shape == 1 else D + 1):
        d, j = place(ordinal)
        nodes[d, j] = fx.leaf(d, j, [fx.advance(secret(d, j, i), d, j, i, 0, fx.w - 1) for i in range(fx.c)])
    for d in range(D - 1, -1, -1):
        for j in range(2**d if shape == 1 else 1):
            nodes[d, j] = fx.parent(d, j, nodes[d + 1, 2 * j], nodes[d + 1, 2 * j + 1])
    root = nodes[0, 0]

    d, j = place(q)
    R = hmac.new(sk_prf, be(scheme, 1) + pk_seed + fx.pos(d, j) + root + M, hashlib.sha256).digest()[: fx.n]
    inner = sha256(fx.P + fx.A(d, j, 19, 0, 0) + R + root + M)
    md = sha256(fx.P + fx.A(d, j, 20, 0, 0) + R + inner)
    counter = next(x for x in range(2 ** (8 * fx.u)) if sum(fx.grind(d, j, md, x)) == fx.S)
    digits = fx.grind(d, j, md, counter)
    raw = R + b"".join(fx.advance(secret(d, j, i), d, j, i, 0, digits[i]) for i in range(fx.c))
    a, b = d, j
    while a > 0:
        raw += nodes[a, b ^ 1]
        a, b = a - 1, b // 2
    return root + pk_seed, raw + be(counter, fx.u) + be(j, (min(d, 32) + 7) // 8) + be(d, 1)


# ML-DSA


def ml_dsa_verify(openssl, scheme, public_key, M, raw):
    require(len(raw) == ML_DSA[scheme][1], "raw signature size")
    if not openssl:
        return

    def der(tag, body):
        size = len(body)
        head = bytes([size]) if size < 128 else b"\x82" + be(size, 2)
        return bytes([tag]) + head + body

    oid = der(0x06, bytes.fromhex("6086480165030403") + bytes([ML_DSA[scheme][3]]))
    with tempfile.TemporaryDirectory() as tmp:
        paths = {}
        for name, data in (("key", der(0x30, der(0x30, oid) + der(0x03, b"\0" + public_key))), ("msg", M), ("sig", raw)):
            paths[name] = os.path.join(tmp, name)
            with open(paths[name], "wb") as f:
                f.write(data)
        run = subprocess.run(
            [openssl, "pkeyutl", "-verify", "-pubin", "-keyform", "DER", "-inkey", paths["key"], "-rawin", "-in", paths["msg"],
             "-sigfile", paths["sig"], "-pkeyopt", "context-string:pearl/checkpqsig"], capture_output=True, text=True)
    require(run.returncode == 0 and "Verified Successfully" in run.stdout, "ML-DSA signature")


# Transaction and script


def signature_message(tx, index, hash_type, leaf_hash, codesep_pos, annex):
    require(hash_type in HASH_TYPES, "hash type")
    base, anyone = hash_type & 3, hash_type & 0x80
    inputs, outputs = tx["inputs"], tx["outputs"]
    outpoint = lambda i: bytes.fromhex(i["txid"]) + le(i["vout"], 4)
    script = lambda x: var_bytes(bytes.fromhex(x["script_pubkey"]))
    output = lambda o: le(o["amount"], 8) + script(o)
    msg = bytes([hash_type]) + le(tx["version"], 4) + le(tx["locktime"], 4)
    if not anyone:
        msg += sha256(b"".join(map(outpoint, inputs)))
        msg += sha256(b"".join(le(i["amount"], 8) for i in inputs))
        msg += sha256(b"".join(map(script, inputs)))
        msg += sha256(b"".join(le(i["sequence"], 4) for i in inputs))
    if base not in (2, 3):
        msg += sha256(b"".join(map(output, outputs)))
    msg += bytes([2 + (annex is not None)])  # spend type: ext_flag 1
    this = inputs[index]
    if anyone:
        msg += outpoint(this) + le(this["amount"], 8) + script(this) + le(this["sequence"], 4)
    else:
        msg += le(index, 4)
    if annex is not None:
        msg += sha256(var_bytes(annex))
    if base == 3:
        require(index < len(outputs), "SINGLE without an output")
        msg += sha256(output(outputs[index]))
    return tagged("TapSighash", b"\0" + msg + leaf_hash + b"\0" + le(codesep_pos, 4))


def truth(item):
    return any(item[:-1]) or (len(item) > 0 and item[-1] not in (0, 0x80))


class Run:
    """One spend through a leaf. After run(), messages holds the message of each nonempty signature check."""

    def __init__(self, tx, index, witness, openssl=None):
        self.tx, self.index, self.openssl = tx, index, openssl
        self.budget = 50 + len(compact_size(len(witness))) + sum(len(var_bytes(item)) for item in witness)
        self.annex = None
        if len(witness) >= 2 and witness[-1][:1] == b"\x50":
            self.annex, witness = witness[-1], witness[:-1]
        require(len(witness) >= 2, "no leaf script")
        self.stack, self.script, control = list(witness[:-2]), witness[-2], witness[-1]
        require(len(control) % 32 == 1 and control[0] & 1, "control block")
        self.leaf_hash = node = tagged("TapLeaf", bytes([control[0] & 0xFE]) + var_bytes(self.script))
        for at in range(1, len(control), 32):
            node = tagged("TapBranch", min(node, control[at : at + 32]) + max(node, control[at : at + 32]))
        require(bytes.fromhex(tx["inputs"][index]["script_pubkey"]) == b"\x52\x20" + node, "Merkle root")
        require(control[0] == LEAF_VERSION | 1, "leaf version")
        require(all(len(item) <= MAX_ITEM for item in self.stack), "item size")
        self.alt, self.codesep, self.messages = [], 0xFFFFFFFF, []
        self.unverified = False  # an ML-DSA signature was accepted without OpenSSL

    def pop(self):
        require(self.stack, "stack underflow")
        return self.stack.pop()

    def charge(self, units):
        self.budget -= units
        require(self.budget >= 0, "budget")

    def read(self):
        item = self.pop()
        self.charge((len(item) + 63) // 64)
        return item

    def number(self):
        item = self.pop()
        require(len(item) <= 1, "the vectors use only small numbers")
        return item[0] if item else 0

    def push_number(self, value):
        self.stack.append(bytes([value]) if value else b"")

    def check_signature(self):
        scheme = self.pop()
        require(len(scheme) == 1 and scheme[0] in {**ML_DSA, **FXMSS}, "identifier")
        scheme = scheme[0]
        key_size = ML_DSA[scheme][0] if scheme in ML_DSA else 2 * FXMSS[scheme][0]
        public_key = self.pop()
        require(len(public_key) == key_size, "public key size")
        signature = self.pop()
        if not signature:
            self.stack.append(b"")
            return
        raw, hash_type = signature[:-1], signature[-1]
        self.charge(ML_DSA[scheme][2] if scheme in ML_DSA else FXMSS[scheme][6])
        M = signature_message(self.tx, self.index, hash_type, self.leaf_hash, self.codesep, self.annex)
        if scheme in ML_DSA:
            ml_dsa_verify(self.openssl, scheme, public_key, M, raw)
            self.unverified |= not self.openssl
        else:
            fxmss_verify(scheme, public_key, M, raw)
        self.messages.append((M, hash_type, raw))
        self.stack.append(b"\x01")

    def run(self):
        script, at, ordinal, taken = self.script, 0, -1, []
        while at < len(script):
            op, data = script[at], None
            at, ordinal = at + 1, ordinal + 1
            if op <= 0x4E:
                size = op
                if op >= 0x4C:
                    width = 1 << (op - 0x4C)
                    size, at = int.from_bytes(script[at : at + width], "little"), at + width
                data = script[at : at + size]
                at += size
                require(len(data) == size and size <= MAX_ITEM, "push size")
            active = all(taken)
            if op == 0x63:  # IF
                condition = self.pop() if active else b""
                require(condition in (b"", b"\x01"), "minimal IF")
                taken.append(condition == b"\x01")
            elif op == 0x68:  # ENDIF
                require(taken, "ENDIF")
                taken.pop()
            elif active:
                self.step(op, data, ordinal)
        require(not taken and len(self.stack) == 1 and truth(self.stack[0]), "final stack")
        return self

    def step(self, op, data, ordinal):
        stack = self.stack
        if data is not None:
            stack.append(data)
        elif 0x51 <= op <= 0x60:
            stack.append(bytes([op - 0x50]))
        elif op == 0x69:  # VERIFY
            require(truth(self.read()), "VERIFY")
        elif op == 0x6B:  # TOALTSTACK
            self.alt.append(self.pop())
        elif op == 0x6C:  # FROMALTSTACK
            require(self.alt, "alternate stack underflow")
            stack.append(self.alt.pop())
        elif op == 0x6D:  # 2DROP
            self.pop(), self.pop()
        elif op == 0x73:  # IFDUP
            item = self.read()
            stack.extend([item, item] if truth(item) else [item])
        elif op == 0x75:  # DROP
            self.pop()
        elif op == 0x76:  # DUP
            item = self.pop()
            stack.extend([item, item])
        elif op == 0x7E:  # CAT
            b, a = self.pop(), self.pop()
            require(len(a + b) <= MAX_ITEM, "CAT size")
            self.charge((len(a + b) + 63) // 64)
            stack.append(a + b)
        elif op in (0x87, 0x88):  # EQUAL, EQUALVERIFY
            equal = self.read() == self.read()
            if op == 0x87:
                stack.append(b"\x01" if equal else b"")
            else:
                require(equal, "EQUALVERIFY")
        elif op == 0x91:  # NOT
            self.push_number(int(self.number() == 0))
        elif op == 0x93:  # ADD
            self.push_number(self.number() + self.number())
        elif op == 0x9C:  # NUMEQUAL
            self.push_number(int(self.number() == self.number()))
        elif op == 0xA8:  # SHA256
            stack.append(sha256(self.read()))
        elif op == 0xAA:  # HASH256
            stack.append(sha256(sha256(self.read())))
        elif op == 0xAB:  # CODESEPARATOR
            self.codesep = ordinal
        elif op in (0xAC, 0xAD):  # CHECKSIG, CHECKSIGVERIFY
            self.check_signature()
            if op == 0xAD:
                require(self.pop(), "CHECKSIGVERIFY")
        elif op in (0xA6, 0xA7, 0xA9, 0xBA, 0xDE):  # RIPEMD160, SHA1, HASH160, CHECKSIGADD, CHECKXMSSSIG
            raise Fail("opcode %02x fails in this leaf version" % op)
        else:
            raise AssertionError("opcode %02x is not in the vectors" % op)


def expand(parts):
    return b"".join(bytes.fromhex(p["hex"]) * p["repeat"] for p in parts)


def main(path, openssl=None):
    with open(path) as f:
        doc = json.load(f)
    assert doc["leaf_version"] == "%02x" % LEAF_VERSION
    tx = doc["transaction"]

    for vec in doc["spend_vectors"]:
        result = Run(tx, vec["input"], [bytes.fromhex(x) for x in vec["witness"]], openssl).run()
        assert result.budget == vec["budget_remaining"], vec["comment"]
        assert result.messages, vec["comment"]
        for M, hash_type, _ in result.messages:
            assert (M.hex(), "%02x" % hash_type) == (vec["message"], vec["hash_type"]), vec["comment"]
        for signer in vec.get("fxmss_signers", []):
            public_key, raw = fxmss_sign(signer, bytes.fromhex(vec["message"]))
            assert public_key.hex() == signer["public_key"], vec["comment"]
            assert raw in [r for _, _, r in result.messages], vec["comment"]

    skipped = 0
    for vec in doc["invalid_witnesses"]:
        try:
            result = Run(tx, vec["input"], [bytes.fromhex(x) for x in vec["witness"]], openssl).run()
        except Fail:
            continue
        assert result.unverified, "accepted: " + vec["comment"]
        skipped += 1

    for vec in doc["script_vectors"]:
        script = expand(vec["leaf_script"])
        root = tagged("TapLeaf", bytes([LEAF_VERSION]) + var_bytes(script))
        one = {"inputs": [{"script_pubkey": "5220" + root.hex()}]}
        witness = [expand(parts) for parts in vec["items"]] + [script, bytes([LEAF_VERSION | 1])]
        try:
            run = Run(one, 0, witness)
            start = run.budget
            used = start - run.run().budget
            assert vec["valid"] and used == vec["units_deducted"], vec["comment"]
        except Fail as why:
            assert not vec["valid"], "%s: %s" % (vec["comment"], why)

    for vec in doc["fxmss_vectors"]:
        public_key, M, raw = (bytes.fromhex(vec[name]) for name in ("public_key", "message", "raw_signature"))
        try:
            fxmss_verify(vec["id"], public_key, M, raw)
        except Fail as why:
            # The named check must be the one that fails. Otherwise the vector would not show that it is missing.
            assert not vec["valid"] and str(why) == vec["failed_check"], "%s: %s" % (vec["comment"], why)
        else:
            assert vec["valid"], "accepted: " + vec["comment"]
        if "signer" in vec:
            assert fxmss_sign(vec["signer"], M) == (public_key, raw), vec["comment"]

    print("ok: %d spends, %d invalid witnesses, %d scripts, %d FXMSS signatures" % (
        len(doc["spend_vectors"]), len(doc["invalid_witnesses"]) - skipped, len(doc["script_vectors"]),
        len(doc["fxmss_vectors"])))
    if not openssl:
        print("ML-DSA signatures were not verified, which leaves out %d invalid witnesses: pass the path of an OpenSSL 3.5 or "
              "later binary" % skipped)


if __name__ == "__main__":
    main(*sys.argv[1:3])
