"""Sign a built MPKG on a protected branch, submit the same bytes on a tag."""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import struct
import tarfile
import time
import tomllib
import urllib.parse
import urllib.request
import uuid

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

CA = "https://ca.mochios.org"
STORE = "https://store.mochios.org/api/v1/submissions"
CHUNK = 64 << 20
env = os.environ


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).digest()


class Direct(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError("redirect refused")


def request(url, token, method="GET", data=None, headers=None):
    h = {"Authorization": "Bearer " + token, **(headers or {})}
    if isinstance(data, dict):
        h["Content-Type"] = "application/json"
        data = json.dumps(data).encode()
    req = urllib.request.Request(url, data, h, method=method)
    with urllib.request.build_opener(Direct).open(req, timeout=120) as response:
        raw = response.read(524289)
        require(len(raw) <= 524288, "oversized response")
        return raw


def oidc(audience):
    url = urllib.parse.urlsplit(env["ACTIONS_ID_TOKEN_REQUEST_URL"])
    require(url.scheme == "https" and url.netloc.endswith(".actions.githubusercontent.com"), "OIDC endpoint")
    query = dict(urllib.parse.parse_qsl(url.query), audience=audience)
    raw = request(url._replace(query=urllib.parse.urlencode(query)).geturl(), env["ACTIONS_ID_TOKEN_REQUEST_TOKEN"])
    return json.loads(raw)["value"]


def package(data, signed):
    require(data[:4] == b"MPKG" and len(data) <= 256 << 20, "MPKG")
    if signed:
        require(data[4:16] == struct.pack(">IQ", 2, len(data)-4) and data[-4:] == bytes(4), "MPKG v2")
        stream = data[16:-4]
    else:
        require(data[4:32] == struct.pack("<IIQ12x", 1, 32, len(data)-32), "unsigned MPKG")
        stream = data[32:]
    files = {}
    end = 0
    with tarfile.open(fileobj=io.BytesIO(stream), mode="r:") as tar:
        for entry in tar:
            require(entry.isreg() and entry.name not in files and entry.offset_data == end+512 and
                    ".." not in entry.name.split("/") and len(files) < 4096, "invalid member")
            files[entry.name] = tar.extractfile(entry).read()
            end = entry.offset_data + (entry.size+511)//512*512
    require(len(stream)-end >= 1024 and not any(stream[end:]), "invalid tar end")
    manifest = files.pop("manifest.toml")
    doc = tomllib.loads(manifest.decode())
    pkg = doc["package"]
    require(pkg["id"] == env["BUNDLE"], "wrong bundle")
    for item in doc["file"]:
        require(item["path"].startswith("$/"), "unsupported file path")
        payload = files.pop("payload/bundle/" + item["path"][2:])
        require(len(payload) == item["size"] and "sha256:"+sha(payload).hex() == item["digest"], "payload mismatch")
    expected = {"signatures/"+n for n in ("manifest.sig", "developer.cert", "timestamp.jws")}
    require(set(files) == (expected if signed else set()), "unexpected members")
    return pkg, manifest, stream[:end]


def entry(name, value):
    info = tarfile.TarInfo("signatures/"+name)
    info.size = len(value)
    return info.tobuf(tarfile.USTAR_FORMAT) + value + bytes(-len(value) % 512)


def verify_stamp(proof, imprint, serial, bundle, start, end):
    from datetime import datetime
    head, body, sig = proof.split(b".")
    public = bytes.fromhex(env["TIMESTAMP_KEY"])
    def decode(part):
        return base64.urlsafe_b64decode(part+b"===")
    Ed25519PublicKey.from_public_bytes(public).verify(decode(sig), head+b"."+body)
    require(json.loads(decode(head)) == dict(alg="Ed25519",typ="mochios-mpkg-timestamp+jws",
                                             kid=sha(public).hex()), "timestamp key mismatch")
    record = json.loads(decode(body))
    when = datetime.fromisoformat(record["issued_at"]).timestamp()
    require(start <= when < end and when <= time.time()+60 and record["version"] == 1 and
            record["bundle_id"] == bundle and record["serial"] == serial and
            record["imprint_sha256"] == imprint, "timestamp mismatch")


def sign(data, check):
    pkg, manifest, stream = package(data, False)
    message = b"mochios-mpkg-manifest-v1\0" + sha(manifest)
    if check:
        key = Ed25519PrivateKey.generate()
        key.public_key().verify(key.sign(message), message)
        print("Ephemeral manifest signature verified:", pkg["id"], pkg["version"])
        return
    require(env["GITHUB_EVENT_NAME"] == "push" and env["GITHUB_REF_PROTECTED"] == "true" and env["GITHUB_REF_TYPE"] == "branch", "protected branch required")
    key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(env["SIGNING_SEED"], validate=True))
    issuer = bytes.fromhex(env["ISSUER_KEY"])
    token = oidc(CA+"/signing")
    obj = json.loads(request(CA+"/v1/apps/"+pkg["id"]+"/certificates/current", token))
    cert = base64.urlsafe_b64decode(obj["certificate"]+"===")
    Ed25519PublicKey.from_public_bytes(issuer).verify(cert[-64:], b"mochios-certificate-v1\0"+cert[:-64])
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    start, end = struct.unpack_from("<QQ", cert, 116)
    serial = str(int.from_bytes(cert[12:20], "little"))
    require(cert[:4] == b"MCER" and cert[20:116] == sha(issuer)+sha(public)+public and
            cert[180:180+int.from_bytes(cert[178:180],"little")] == pkg["id"].encode() and
            start <= time.time() < end and obj["revoked_at"] is None and serial == obj["serial"], "certificate mismatch")
    signature = key.sign(message)
    fields = [struct.pack(">I", 2), cert, manifest, signature]
    imprint = sha(b"".join(struct.pack(">Q",len(x))+x for x in fields)).hex()
    proof = request(CA+"/v1/timestamps", token, "POST",
                    dict(bundle_id=pkg["id"], serial=serial, imprint_sha256=imprint),
                    {"Idempotency-Key": str(uuid.uuid5(uuid.NAMESPACE_URL, CA+"/"+imprint))})
    require(len(proof) <= 16384 and re.fullmatch(rb"[\w-]+\.[\w-]+\.[\w-]+", proof), "invalid timestamp")
    verify_stamp(proof, imprint, serial, pkg["id"], start, end)
    stream += entry("developer.cert", cert)+entry("manifest.sig", signature)+entry("timestamp.jws", proof)+bytes(1024)
    signed = b"MPKG"+struct.pack(">IQ",2,16+len(stream))+stream+bytes(4)
    package(signed, True)
    Path("signed.mpkg").write_bytes(signed)


def submit(data):
    pkg, _, _ = package(data, True)
    require(env["GITHUB_EVENT_NAME"] == "push" and env["GITHUB_REF"] == "refs/tags/v"+pkg["version"], "version mismatch")
    meta = dict(bundle_id=pkg["id"], version=pkg["version"], architecture=pkg["architecture"],
                abi=pkg["abi"], min_os_version=env["MIN_OS"], size=len(data), sha256=sha(data).hex())
    job = json.loads(request(STORE, oidc(STORE), "POST", meta))
    sid = job["submission_id"]
    require(re.fullmatch(r"[\w-]+",sid), "invalid submission")
    base = STORE+"/"+sid
    if job["state"] == "awaiting_upload":
        upload = job["upload"]
        require(upload["url"] == base+"/package", "unexpected upload destination")
        for i in range(0,len(data),CHUNK):
            part = data[i:i+CHUNK]
            headers = {"Content-Type":"application/octet-stream"}
            url = upload["url"]
            if len(data)>CHUNK:
                url += "?part="+str(i//CHUNK)
                headers["X-Part-SHA256"] = sha(part).hex()
            request(url, upload["token"], "PUT", part, headers)
    if job["state"] in ("awaiting_upload","uploaded"):
        job = json.loads(request(base+"/complete", oidc(STORE), "POST"))
    require(job["submission_id"] == sid and job["state"] == "received", "receipt missing")
    print("AppStore received", sid, meta["sha256"])


if __name__ == "__main__":
    path = Path(env["PACKAGE"])
    require(path.stat().st_size <= 256 << 20, "package too large")
    if env["MODE"] == "submit":
        submit(path.read_bytes())
    else:
        require(env["MODE"] in ("sign","check"), "mode")
        sign(path.read_bytes(), env["MODE"] == "check")
