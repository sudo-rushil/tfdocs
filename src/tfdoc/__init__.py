import argparse
import difflib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import httpx2
from rich.console import Console
from rich.markdown import Markdown
from rich.progress import track

REGISTRY = "https://registry.terraform.io"
LOCK = ".terraform.lock.hcl"
WORKERS = 8
PAGE = 100

# address kind -> (registry category, key in `terraform providers schema -json`)
KINDS = {
    "resource": ("resources", "resource_schemas"),
    "data": ("data-sources", "data_source_schemas"),
    "ephemeral": ("ephemeral-resources", "ephemeral_resource_schemas"),
    "action": ("actions", "action_schemas"),
    "list": ("list-resources", "list_resource_schemas"),
}
CATEGORY_KIND = {category: kind for kind, (category, _) in KINDS.items()}

err = Console(stderr=True)


class Fail(Exception):
    pass


class NotFound(Fail):
    pass


@dataclass
class Doc:
    name: str
    category: str
    slug: str
    type: str | None
    version: str | None


@dataclass
class Provider:
    source: str
    version: str
    lock: Path | None
    pinned: bool = False

    @property
    def name(self) -> str:
        return self.source.split("/")[-1]


def parse_address(address: str) -> Doc:
    address, _, version = address.partition("@")
    version = version or None
    if m := re.fullmatch(r"provider::(\w+)::(\w+)", address):
        return Doc(m[1], "functions", m[2], None, version)
    kind, _, rest = address.partition(".")
    if kind == "provider" and rest:
        return Doc(rest, "overview", "index", None, version)
    if kind == "guide" and "." in rest:
        name, _, slug = rest.partition(".")
        return Doc(name, "guides", slug, None, version)
    if kind in KINDS and "_" in rest:
        name, _, slug = rest.partition("_")
        return Doc(name, KINDS[kind][0], slug, rest, version)
    raise Fail(
        f"cannot read {address!r}: use resource.aws_instance, data.aws_ami, ephemeral.*, "
        "action.*, list.*, provider::aws::arn_parse, provider.aws, or guide.aws.<slug>"
    )


def address_of(name: str, entry: dict) -> str:
    category, slug = entry["category"], entry["slug"]
    if category == "functions":
        return f"provider::{name}::{slug}"
    if category == "overview":
        return f"provider.{name}"
    if category == "guides":
        return f"guide.{name}.{slug}"
    return f"{CATEGORY_KIND.get(category, category)}.{name}_{slug}"


def cache_root() -> Path:
    if path := os.environ.get("TFDOC_CACHE"):
        return Path(path)
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "tfdoc"
    if os.name == "nt":
        return Path(os.environ["LOCALAPPDATA"]) / "tfdoc" / "Cache"
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "tfdoc"


def save(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    tmp.write_text(text)
    os.replace(tmp, path)


def read_lock(path: Path) -> list[tuple[str, str]]:
    text = path.read_text()
    return re.findall(
        r'provider "(?:[^/"]+/)?([^"]+)" \{\s*version\s*=\s*"([^"]+)"', text
    )


def find_locks(start: Path) -> list[Path]:
    for d in [start, *start.parents]:
        if (d / LOCK).is_file():
            return [d / LOCK]
        if (d / ".jj").exists() or (d / ".git").exists():
            found = []
            for root, dirs, files in os.walk(d):
                dirs[:] = [
                    x
                    for x in dirs
                    if not x.startswith(".") and x not in ("node_modules", "target")
                ]
                if LOCK in files:
                    found.append(Path(root) / LOCK)
            return sorted(found)
    return []


def shown(path: Path | None, pinned: bool = False) -> str:
    if path is None:
        return "pinned by @version" if pinned else "latest (no lock file)"
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


class Registry:
    def __init__(self) -> None:
        self.http = httpx2.Client(
            base_url=REGISTRY,
            timeout=30,
            follow_redirects=True,
            headers={"user-agent": "tfdoc"},
            transport=httpx2.HTTPTransport(retries=3),
        )

    def get(self, path: str, params: dict | None = None) -> dict:
        for attempt in range(8):
            r = self.http.get(path, params=params)
            if r.status_code != 429 and r.status_code < 500:
                break
            try:
                wait = float(r.headers["retry-after"])
            except (KeyError, ValueError):
                wait = random.uniform(0, min(60, 2**attempt))
            time.sleep(wait)
        if r.status_code == 404:
            raise NotFound(f"not in the registry: {path}")
        if r.status_code == 429:
            raise Fail(
                "the Terraform registry is rate-limiting you (HTTP 429); cached pages still work, try again later"
            )
        r.raise_for_status()
        return r.json()

    def latest(self, source: str) -> str:
        return self.get(f"/v1/providers/{source}")["version"]

    def dir(self, p: Provider) -> Path:
        return cache_root() / p.source / p.version

    def version_id(self, p: Provider) -> str:
        path = self.dir(p) / "id"
        if path.exists():
            return path.read_text()
        versions = self.get(f"/v2/providers/{p.source}/provider-versions")["data"]
        ids = [v["id"] for v in versions if v["attributes"]["version"] == p.version]
        if not ids:
            raise Fail(f"{p.source} has no version {p.version} in the registry")
        save(path, ids[0])
        return ids[0]

    def query(self, p: Provider, **filters) -> list[dict]:
        params = {
            "filter[provider-version]": self.version_id(p),
            "filter[language]": "hcl",
        }
        params |= {f"filter[{k}]": v for k, v in filters.items()}
        return self.get("/v2/provider-docs", params)["data"]

    def index(self, p: Provider) -> list[dict]:
        path = self.dir(p) / "index.json"
        if path.exists():
            return json.loads(path.read_text())
        self.version_id(p)
        entries, first = [], 1
        with ThreadPoolExecutor(WORKERS) as pool:
            while True:
                pages = list(
                    pool.map(
                        lambda n: self.query_page(p, n), range(first, first + WORKERS)
                    )
                )
                for page in pages:
                    entries += [{"id": e["id"], **e["attributes"]} for e in page]
                if any(len(page) < PAGE for page in pages):
                    break
                first += WORKERS
        entries = [
            {k: e[k] for k in ("id", "category", "slug", "subcategory")}
            for e in entries
        ]
        save(path, json.dumps(entries))
        return entries

    def query_page(self, p: Provider, n: int) -> list[dict]:
        params = {
            "filter[provider-version]": self.version_id(p),
            "filter[language]": "hcl",
            "page[size]": PAGE,
            "page[number]": n,
        }
        return self.get("/v2/provider-docs", params)["data"]

    def fetch(self, p: Provider, entry: dict) -> str:
        path = self.dir(p) / entry["category"] / f"{entry['slug']}.md"
        if path.exists():
            return path.read_text()
        content = self.get(f"/v2/provider-docs/{entry['id']}")["data"]["attributes"][
            "content"
        ]
        save(path, content)
        return content

    def doc(self, p: Provider, doc: Doc) -> str:
        path = self.dir(p) / doc.category / f"{doc.slug}.md"
        if path.exists():
            return path.read_text()
        if (self.dir(p) / "index.json").exists():
            hits = [
                e
                for e in self.index(p)
                if e["category"] == doc.category and e["slug"] == doc.slug
            ]
        else:
            hits = self.query(p, category=doc.category, slug=doc.slug)
        if not hits:
            known = [address_of(p.name, e) for e in self.index(p)]
            near = difflib.get_close_matches(address_of(p.name, vars(doc)), known, n=5)
            hint = f"; did you mean {', '.join(near)}?" if near else ""
            raise Fail(f"{p.source} {p.version} has no {doc.category}/{doc.slug}{hint}")
        return self.fetch(
            p, {"id": hits[0]["id"], "category": doc.category, "slug": doc.slug}
        )

    def schemas(self, p: Provider) -> Path | None:
        """Split the local provider's schema into one file per type, once per version."""
        out = self.dir(p) / "schema"
        if out.exists():
            return out
        if p.lock is None or not shutil.which("terraform"):
            return None
        plugins = p.lock.parent / ".terraform" / "providers"
        if not (plugins / "registry.terraform.io" / p.source / p.version).is_dir():
            return None
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            shutil.copy(p.lock, t / LOCK)
            (t / ".terraform").mkdir()
            (t / ".terraform" / "providers").symlink_to(plugins)
            (t / "main.tf").write_text(
                f'terraform {{\n  required_providers {{\n    {p.name} = {{ source = "{p.source}", version = "{p.version}" }}\n  }}\n}}\n'
            )
            run = subprocess.run(
                ["terraform", "providers", "schema", "-json"],
                cwd=t,
                capture_output=True,
            )
            if run.returncode != 0:
                err.print(f"[yellow]tfdoc: no schema: {run.stderr.decode().strip()}[/]")
                return None
            schema = next(iter(json.loads(run.stdout)["provider_schemas"].values()))
            staging = t / "schema"
            for _, key in KINDS.values():
                for type, s in schema.get(key, {}).items():
                    save(staging / key / f"{type}.json", json.dumps(s["block"]))
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(staging, out)
        return out

    def schema(self, p: Provider, doc: Doc) -> dict | None:
        key = KINDS.get(CATEGORY_KIND.get(doc.category, ""), (None, None))[1]
        if key is None or doc.type is None or (root := self.schemas(p)) is None:
            return None
        path = root / key / f"{doc.type}.json"
        return json.loads(path.read_text()) if path.exists() else None


def resolve(
    reg: Registry, name: str, version: str | None, source: str | None, lock: Path | None
) -> Provider:
    locks = [lock] if lock else find_locks(Path.cwd())
    pins: dict[tuple[str, str], list[Path]] = {}
    for path in locks:
        for src, ver in read_lock(path):
            if (source and src == source) or (
                not source and src.split("/")[-1] == name
            ):
                pins.setdefault((src, ver), []).append(path)
    if version:
        same = [(src, paths[0]) for (src, ver), paths in pins.items() if ver == version]
        src = (
            same[0][0]
            if same
            else source or next((s for s, _ in pins), f"hashicorp/{name}")
        )
        return Provider(src, version, same[0][1] if same else None, pinned=not same)
    if len(pins) > 1:
        lines = "\n".join(
            f"  {src} {ver}: {', '.join(map(shown, paths))}"
            for (src, ver), paths in pins.items()
        )
        raise Fail(f"lock files disagree on {name}; pass --lock or @version:\n{lines}")
    if pins:
        (src, ver), paths = next(iter(pins.items()))
        return Provider(src, ver, paths[0])
    src = source or f"hashicorp/{name}"
    try:
        return Provider(src, reg.latest(src), None)
    except NotFound:
        raise Fail(
            f"no lock file names {name} and {src} is not in the registry; pass --provider namespace/name"
        )


def provider_spec(spec: str) -> tuple[str, str | None, str | None]:
    """`aws`, `aws@6.74.0`, or `hashicorp/aws@6.74.0` -> (name, version, source)."""
    spec, _, version = spec.partition("@")
    source = spec if "/" in spec else None
    return spec.split("/")[-1], version or None, source


def type_text(t) -> str:
    if isinstance(t, str):
        return t
    kind, inner = t
    if kind == "object":
        return (
            "object({"
            + ", ".join(f"{k}: {type_text(v)}" for k, v in inner.items())
            + "})"
        )
    if kind == "tuple":
        return "tuple([" + ", ".join(map(type_text, inner)) + "])"
    return f"{kind}({type_text(inner)})"


def schema_lines(block: dict, depth: int = 0) -> list[str]:
    pad = "  " * depth
    lines = []
    for name, a in sorted(block.get("attributes", {}).items()):
        flags = " ".join(
            f
            for f in ("required", "optional", "computed", "sensitive", "deprecated")
            if a.get(f)
        )
        nested = a.get("nested_type")
        kind = f"{nested['nesting_mode']} object" if nested else type_text(a["type"])
        lines.append(f"{pad}{name}  {kind}  {flags}")
        if a.get("description"):
            lines.append(f"{pad}  # {' '.join(a['description'].split())}")
        if nested:
            lines += schema_lines(nested, depth + 1)
    for name, b in sorted(block.get("block_types", {}).items()):
        mode = b["nesting_mode"]
        if mode in ("list", "set", "map"):
            mode += f" {b.get('min_items', 0)}..{b.get('max_items') or '*'}"
        lines.append(f"{pad}{name}  block {mode}")
        lines += schema_lines(b["block"], depth + 1)
    return lines


def show(markdown: str, plain: bool) -> None:
    if plain:
        print(markdown)
    else:
        Console().print(Markdown(markdown, code_theme="ansi_dark"))


def cmd_doc(reg: Registry, args) -> None:
    doc = parse_address(args.address)
    name, version, source = (
        provider_spec(args.provider) if args.provider else (doc.name, None, None)
    )
    p = resolve(reg, name, doc.version or version, source, args.lock)
    body = re.sub(r"\A---\n.*?\n---\n+", "", reg.doc(p, doc), flags=re.S)
    text = f"`{p.source} {p.version}` · `{args.address}` · `{shown(p.lock, p.pinned)}`\n\n{body}"
    if (schema := reg.schema(p, doc)) is not None:
        text += (
            "\n\n## Local provider schema\n\n```text\n"
            + "\n".join(schema_lines(schema))
            + "\n```\n"
        )
    show(text, args.print or not sys.stdout.isatty())


def cmd_ls(reg: Registry, args) -> None:
    name, version, source = provider_spec(args.provider_spec)
    p = resolve(reg, name, version, source, args.lock)
    err.print(f"{p.source} {p.version} · {shown(p.lock, p.pinned)}", style="dim")
    for address in sorted(address_of(p.name, e) for e in reg.index(p)):
        if not args.filter or args.filter in address:
            print(address)


def cmd_sync(reg: Registry, args) -> None:
    if args.providers:
        providers = [resolve(reg, *provider_spec(s), args.lock) for s in args.providers]
    else:
        locks = [args.lock] if args.lock else find_locks(Path.cwd())
        if not locks:
            raise Fail(
                "no lock file found; name a provider, e.g. tfdoc sync hashicorp/aws@6.74.0"
            )
        seen = {(src, ver): path for path in locks for src, ver in read_lock(path)}
        providers = [Provider(src, ver, path) for (src, ver), path in seen.items()]
    for p in providers:
        entries = reg.index(p)
        todo = [
            e
            for e in entries
            if not (reg.dir(p) / e["category"] / f"{e['slug']}.md").exists()
        ]
        with ThreadPoolExecutor(WORKERS) as pool:
            jobs = pool.map(lambda e: reg.fetch(p, e), todo)
            for _ in track(
                jobs,
                total=len(todo),
                description=f"{p.source} {p.version}",
                console=err,
            ):
                pass
        has_schema = reg.schemas(p) is not None
        err.print(
            f"{p.source} {p.version}: {len(entries)} pages, schema {'yes' if has_schema else 'no'} · {reg.dir(p)}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="tfdoc", description="Terraform provider docs for the versions you pin."
    )
    parser.add_argument(
        "--lock", type=Path, help="lock file, or the folder that holds it"
    )
    sub = parser.add_subparsers(dest="cmd")
    ls = sub.add_parser("ls", help="list every address of a provider")
    ls.add_argument(
        "provider_spec", metavar="PROVIDER", help="aws, aws@6.74.0, or hashicorp/aws"
    )
    ls.add_argument("filter", nargs="?", help="keep addresses that contain this text")
    sync = sub.add_parser(
        "sync", help="download every page of the locked (or named) providers"
    )
    sync.add_argument("providers", nargs="*", metavar="PROVIDER")
    for p in (ls, sync):
        p.add_argument("--lock", type=Path, default=argparse.SUPPRESS)

    argv = sys.argv[1:]
    if (
        argv
        and argv[0] not in ("ls", "sync", "-h", "--help")
        and not argv[0].startswith("--lock")
    ):
        doc = argparse.ArgumentParser(
            prog="tfdoc", description="Show the docs page for one address."
        )
        doc.add_argument(
            "address",
            help="resource.aws_instance, data.aws_ami@6.72.0, provider::aws::arn_parse, ...",
        )
        doc.add_argument(
            "--lock", type=Path, help="lock file, or the folder that holds it"
        )
        doc.add_argument(
            "--provider", help="namespace/name[@version], when no lock file names it"
        )
        doc.add_argument(
            "--print",
            action="store_true",
            help="print plain markdown (default when not a terminal)",
        )
        args = doc.parse_args(argv)
        run = cmd_doc
    else:
        args = parser.parse_args(argv)
        run = {"ls": cmd_ls, "sync": cmd_sync}.get(args.cmd)
        if run is None:
            parser.print_help()
            return
    if args.lock and args.lock.is_dir():
        args.lock = args.lock / LOCK
    if args.lock:
        args.lock = args.lock.resolve()
    try:
        run(Registry(), args)
    except Fail as e:
        err.print(f"tfdoc: {e}", style="red", highlight=False)
        sys.exit(1)
    except BrokenPipeError:
        # the reader closed the pipe early, e.g. `| head`; stop Python's flush at exit from failing too
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(141)
