"""Harbor 私有容器。一个容器持有一个世界，选手只接触单条 CLI 回执。"""

import asyncio
from pathlib import Path
import secrets

from ..task import canonical, digest, parse
from .client import MAX_REQUEST_BYTES, SOCKET_PATH
from .spec import Task
from .trial import RequestError, Trial, render


def rejected():
    return {"exit_code": 2, "stdout": "", "stderr": "labdojo: request rejected\n"}


class Service:
    def __init__(self, path):
        root = Path(path)
        host = parse((root / "host.json").read_bytes())
        self.token = host["token"]
        if type(self.token) is not str or len(self.token) != 64 or not self.token.isascii():
            raise ValueError("invalid private verification credential")
        self.trial = Trial(Task.read(root / "task"), mode="harbor", **host["options"])
        if any(self.trial.identity[key] != host[key] for key in ("runtime", "task_sha256")):
            raise ValueError("private task or runtime differs from export")
        self.failed = False
        self.post_seal = []
        self.verified = False

    def request(self, obj):
        if self.failed or type(obj) is not dict:
            return rejected()
        if (obj.keys() == {"op", "token"} and obj["op"] == "verify"
                and type(obj["token"]) is str and obj["token"].isascii()
                and secrets.compare_digest(self.token, obj["token"])):
            self.trial.finish()
            sealed = self.trial.record()
            Trial.replay(sealed)
            self.verified = True
            # 传输层的额外拒绝不改变原生账本、封存摘要或预算。
            return {"record": sealed, "post_seal": list(self.post_seal)}
        if obj.keys() != {"op", "argv", "id"} or obj["op"] != "cli":
            return rejected()
        try:
            return render(self.trial.command(obj["argv"], key=obj["id"]))
        except RequestError:
            if self.trial.status != "open" and not self.verified:
                if len(self.post_seal) >= 512:
                    self.failed = True
                else:
                    self.post_seal.append(digest(obj["argv"]))
            return rejected()

    async def serve(self, reader, writer):
        # 从读取到换行有共同限时。request 无 await，同一世界的动作按完整报文到达顺序串行执行。
        try:
            try:
                raw = await asyncio.wait_for(reader.readline(), timeout=5)
                obj = parse(raw) if raw.endswith(b"\n") and len(raw) <= MAX_REQUEST_BYTES else None
            except (ValueError, RecursionError, TimeoutError):
                obj = None
            try:
                reply = canonical(self.request(obj)).encode() + b"\n"
            except Exception:
                # 内核或复验意外失败时不再出分，也不向选手暴露异常堆栈或宿主路径。
                self.failed = True
                reply = canonical(rejected()).encode() + b"\n"
            writer.write(reply)
            await asyncio.wait_for(writer.drain(), timeout=30)
        except (OSError, TimeoutError):
            pass
        finally:
            writer.close()

    async def run(self):
        path = Path(SOCKET_PATH)
        if path.is_socket():
            path.unlink()
        server = await asyncio.start_unix_server(self.serve, path, limit=MAX_REQUEST_BYTES)
        path.chmod(0o666)
        async with server:
            await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(Service(".").run())
