import argparse
import concurrent.futures
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import tarfile

FRAME_BYTES = 64_000_000
CHUNK_BYTES = 104_857_600
ARCHIVE = "data.tar.zst"
MANIFEST = "manifest.json"


def git(folder, *arguments, data=None):
    return subprocess.run(["git", "-c", "core.bigFileThreshold=1m", "-C", str(folder), *arguments], input=data, check=True, capture_output=True).stdout.decode("utf-8").strip()


def tracked_files(folder):
    listed = git(folder, "ls-files", "-z").split("\0")
    return sorted(name for name in listed if name and not any(part.startswith(".") for part in name.split("/")))


def tar_header(name, size):
    member = tarfile.TarInfo(name)
    member.size, member.mode = size, 0o644
    return member.tobuf(tarfile.GNU_FORMAT, "utf-8", "strict")


def frame(zstd, folder, names, last):
    tar, hashes = bytearray(), {}
    for name in names:
        content = (folder / name).read_bytes()
        hashes[name] = hashlib.sha256(content).hexdigest()
        tar += tar_header(name, len(content)) + content + bytes(-len(content) % 512)
    if last:
        tar += bytes(1024)
    compressed = subprocess.run([zstd, "-q", "-19", "-c"], input=tar, check=True, capture_output=True).stdout
    return tar, compressed, hashes


class Chunks:
    def __init__(self, output):
        self.output, self.chunks, self.file = output, [], None

    def write(self, data):
        while data:
            if self.file is None:
                self.chunks.append({"name": f"{ARCHIVE}.{len(self.chunks):03}", "bytes": 0, "sha256": hashlib.sha256()})
                self.file = open(self.output / self.chunks[-1]["name"], "wb")
            chunk = self.chunks[-1]
            taken = data[:CHUNK_BYTES - chunk["bytes"]]
            self.file.write(taken)
            chunk["sha256"].update(taken)
            chunk["bytes"] += len(taken)
            data = data[len(taken):]
            if chunk["bytes"] == CHUNK_BYTES:
                self.close()

    def close(self):
        if self.file:
            self.file.close()
            self.file = None
        return [{**chunk, "sha256": chunk["sha256"].hexdigest()} for chunk in self.chunks]


def pack(zstd, folder, output):
    names = tracked_files(folder)
    sizes = [(folder / name).stat().st_size for name in names]
    groups, filled = [[]], 0
    for name, size in zip(names, sizes):
        member = 512 + size + (-size % 512)
        if groups[-1] and filled + member > FRAME_BYTES:
            groups.append([])
            filled = 0
        groups[-1].append(name)
        filled += member
    shutil.rmtree(output, ignore_errors=True)
    output.mkdir(parents=True)
    chunks, version, frames, hashes = Chunks(output), hashlib.sha256(), [], {}
    with concurrent.futures.ThreadPoolExecutor(os.cpu_count()) as pool:
        for tar, compressed, hashed in pool.map(lambda index: frame(zstd, folder, groups[index], index == len(groups) - 1), range(len(groups))):
            chunks.write(compressed)
            version.update(tar)
            frames.append(len(compressed))
            hashes.update(hashed)
    return {"version": version.hexdigest(), "codec": "zstd", "files": len(names), "bytes": sum(sizes), "frames": frames, "parts": chunks.close(), "hashes": hashes}


def tree(folder, entries):
    return git(folder, "mktree", data="".join(f"100644 blob {blob}\t{name}\n" for name, blob in entries).encode())


def push(folder, output, manifest, remote, raw):
    blobs = [(part["name"], git(folder, "hash-object", "-w", "--no-filters", str(output / part["name"]))) for part in manifest["parts"]]
    vanilla = git(folder, "rev-parse", "HEAD")
    archive = git(folder, "commit-tree", tree(folder, blobs), "-m", f"Archive of {vanilla}")
    manifest = {**manifest, "commit": archive, "parts": [{**part, "name": f"{raw}{archive}/{part['name']}"} for part in manifest["parts"]]}
    text = json.dumps(manifest, indent=1) + "\n"
    blob = git(folder, "hash-object", "-w", "--stdin", data=text.encode())
    commit = git(folder, "commit-tree", tree(folder, blobs + [(MANIFEST, blob)]), "-p", archive, "-m", f"Manifest of {manifest['version']}")
    git(folder, "push", "--force", remote, f"{commit}:refs/heads/liberty")
    return manifest


def main():
    parser = argparse.ArgumentParser(description="Pack the files git tracks in a game data checkout into the archive Liberty's page downloads.")
    parser.add_argument("data", help="checkout of the game data")
    parser.add_argument("output", help="folder for the archive's parts and manifest.json")
    parser.add_argument("--push", metavar="REMOTE", help="commit the archive as the branch liberty and push it to this remote")
    parser.add_argument("--raw", help="with --push: address that serves a commit's files as <address><commit>/<file>")
    parser.add_argument("--zstd", default=shutil.which("zstd") or "zstd")
    options = parser.parse_args()
    folder, output = pathlib.Path(options.data).resolve(), pathlib.Path(options.output).resolve()
    if options.push and not options.raw:
        parser.error("--push needs --raw")
    manifest = pack(options.zstd, folder, output)
    if options.push:
        manifest = push(folder, output, manifest, options.push, options.raw)
    (output / MANIFEST).write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"{manifest['files']} files, {manifest['bytes']:,} bytes, version {manifest['version']}: {len(manifest['frames'])} frames in {len(manifest['parts'])} parts of {sum(part['bytes'] for part in manifest['parts']):,} bytes")


if __name__ == "__main__":
    main()
