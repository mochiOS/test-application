"""Offline contract tests. No trust material leaves the process."""
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import struct
import tempfile
import time
import unittest
from unittest.mock import patch

import mpkg as m


def public(key):
    return key.public_key().public_bytes(m.Encoding.Raw, m.PublicFormat.Raw)


def encoded(value):
    return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=")


class Pipeline(unittest.TestCase):
    def test_delivery(self):
        data = Path(os.environ["PACKAGE"]).read_bytes()
        package = m.package(data, False)[0]
        bundle = package["id"]
        seed = os.urandom(32)
        issuer = m.Ed25519PrivateKey.generate()
        stamp = m.Ed25519PrivateKey.generate()
        pub = public(m.Ed25519PrivateKey.from_private_bytes(seed))
        now = int(time.time())
        cert = bytearray(180) + bundle.encode()
        cert[:4] = b"MCER"
        struct.pack_into("<HHIQ", cert, 4, 1, 144, len(cert)+64, 42)
        cert[20:116] = m.sha(public(issuer))+m.sha(pub)+pub
        struct.pack_into("<QQIHH", cert, 116, now-10, now+600, 1, 32, 1)
        struct.pack_into("<HH", cert, 176, 1, len(bundle))
        cert += issuer.sign(b"mochios-certificate-v1\0"+bytes(cert))
        url = m.STORE+"/sub_test"
        received = []

        def exchange(endpoint, token, method="GET", data=None, headers=None):
            if endpoint == m.CA+"/v1/apps/"+bundle+"/certificates/current":
                return json.dumps(dict(certificate=base64.urlsafe_b64encode(cert).decode(),
                                       serial="42", revoked_at=None)).encode()
            if endpoint == m.CA+"/v1/timestamps":
                head = dict(alg="Ed25519",typ="mochios-mpkg-timestamp+jws",kid=m.sha(public(stamp)).hex())
                body = dict(data,version=1,issued_at=datetime.now(timezone.utc).isoformat())
                msg = encoded(head)+b"."+encoded(body)
                return msg+b"."+base64.urlsafe_b64encode(stamp.sign(msg)).rstrip(b"=")
            if endpoint == m.STORE:
                self.assertEqual(token,m.STORE)
                return json.dumps(dict(submission_id="sub_test",state="awaiting_upload",
                                       upload=dict(url=url+"/package",token="upload"))).encode()
            if endpoint.startswith(url+"/package"):
                self.assertEqual((token,method),("upload","PUT"))
                received.append(data)
                return b""
            self.assertEqual((token,method,endpoint),(m.STORE,"POST",url+"/complete"))
            return b'{"submission_id":"sub_test","state":"received"}'

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,
                MIN_OS="26.0.0", GITHUB_REF_PROTECTED="true",GITHUB_EVENT_NAME="push",GITHUB_REF_TYPE="branch",
                GITHUB_REF="refs/tags/v"+package["version"], SIGNING_SEED=base64.b64encode(seed).decode(),
                ISSUER_KEY=public(issuer).hex(), TIMESTAMP_KEY=public(stamp).hex()), \
                patch.object(m,"oidc",lambda audience: audience), patch.object(m,"request",exchange):
            from contextlib import chdir
            with chdir(tmp):
                m.sign(data,False)
                signed = Path("signed.mpkg").read_bytes()
                m.submit(signed)
                self.assertEqual(b"".join(received), signed)
                with self.assertRaises((ValueError, m.tarfile.TarError)):
                    m.package(data[:10000]+bytes(1024),False)


if __name__ == "__main__":
    unittest.main()
