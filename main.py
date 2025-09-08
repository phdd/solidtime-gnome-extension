#!/usr/bin/env python3

import contextlib
import email
import hashlib
import json
import re
from email import policy
from email.message import EmailMessage
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path

import click
from dateutil import tz
from dotenv import load_dotenv
from langfuse import Langfuse
from markdownify import markdownify as md

load_dotenv()


def norm_addr(value: str | None) -> str | None:
    if not value:
        return None
    addrs = getaddresses([value])
    if not addrs:
        return None
    return addrs[0][1].lower() if addrs[0][1] else None


def list_addrs(value: str | None) -> list[str]:
    if not value:
        return []
    return [addr.lower() for _, addr in getaddresses([value]) if addr]


def normalize_msg_id(value: str) -> str:
    return value.strip().lstrip("<").rstrip(">").lower()


def extract_bodies(msg: EmailMessage) -> tuple[str | None, str | None]:
    plain, html = None, None
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = (part.get_content_disposition() or "").lower()
            if disp in ("attachment",):
                continue
            if ctype == "text/plain" and plain is None:
                with contextlib.suppress(Exception):
                    plain = part.get_content()
            elif ctype == "text/html" and html is None:
                with contextlib.suppress(Exception):
                    html = part.get_content()
    else:
        ctype = msg.get_content_type()
        try:
            if ctype == "text/plain":
                plain = msg.get_content()
            elif ctype == "text/html":
                html = msg.get_content()
        except Exception:
            pass
    return plain, html


def body_to_markdown(plain: str | None, html: str | None) -> str:
    """Nutzt markdownify immer: HTML bevorzugt, sonst Plaintext."""
    if html and html.strip():
        return md(html, heading_style="ATX", bullets="-", escape_asterisks=False).strip()
    if plain and plain.strip():
        return md(plain, heading_style="ATX", bullets="-", escape_asterisks=False).strip()
    return ""


def parse_eml_file(path: Path) -> dict:
    raw = path.read_bytes()
    msg = email.message_from_bytes(raw, policy=policy.default)

    message_id = normalize_msg_id(msg.get("Message-ID", ""))
    in_reply_to = normalize_msg_id(msg.get("In-Reply-To", ""))

    references_raw = msg.get("References")
    references: list[str] = []
    if references_raw:
        refs = re.findall(r"<([^>]+)>", references_raw)
        refs = [r for r in refs if r.strip()]
        references = [r.strip().lower() for r in refs] or [normalize_msg_id(references_raw)]

    subject = msg.get("Subject")
    from_addr = norm_addr(msg.get("From"))
    to_list = list_addrs(msg.get("To"))
    cc_list = list_addrs(msg.get("Cc"))
    bcc_list = list_addrs(msg.get("Bcc"))

    dt = parsedate_to_datetime(msg.get("Date")) if msg.get("Date") else None
    if dt and dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz.UTC)
    if dt:
        dt = dt.astimezone(tz.UTC)

    plain, html = extract_bodies(msg)
    body_md = body_to_markdown(plain, html)

    sha = hashlib.sha256(raw).hexdigest()

    return {
        "path": str(path),
        "sha256": sha,
        "message_id": message_id,
        "in_reply_to": in_reply_to,
        "references": references,
        "from": from_addr,
        "to": to_list,
        "cc": cc_list,
        "bcc": bcc_list,
        "subject": subject,
        "date_iso": dt.isoformat() if dt else None,
        "body": body_md,
    }


def build_index(docs: list[dict]) -> dict[str, dict]:
    return {d["message_id"]: d for d in docs if d.get("message_id")}


def find_parent(doc: dict, by_id: dict[str, dict]) -> dict | None:
    if doc.get("in_reply_to") and doc["in_reply_to"] in by_id:
        return by_id[doc["in_reply_to"]]
    for mid in reversed(doc.get("references") or []):
        if mid in by_id:
            return by_id[mid]
    return None


@click.command()
@click.option(
    "--eml-dir",
    type=click.Path(exists=True, file_okay=False),
    required=True,
    help="Ordner mit .eml-Dateien",
)
@click.option("--dataset", type=str, required=True, help="Langfuse Dataset-Name")
@click.option("--agent", type=str, required=True, help="Antwortadresse, z.B. a@b.de")
@click.option("--max-items", type=int, default=None, help="Maximale Anzahl Items")
@click.option("--dry-run", is_flag=True, default=False, help="Nur anzeigen, nichts schreiben")
def main(eml_dir, dataset, agent, max_items, dry_run):
    eml_dir = Path(eml_dir)
    agent = agent.lower()

    # 1) E-Mails parsen
    docs = [parse_eml_file(p) for p in eml_dir.rglob("*.eml")]
    if not docs:
        click.echo("Keine .eml-Dateien gefunden.")
        return

    # 2) Index nach Message-ID
    by_id = build_index(docs)

    # 3) Paare bilden: (customer -> agent)
    pairs = []
    for d in docs:
        if d.get("from") != agent:
            continue
        parent = find_parent(d, by_id)
        if not parent or parent.get("from") == agent:
            continue
        pairs.append((parent, d))

    # 4) Deduplizieren: pro Kundenmail nur erste Antwort
    seen = set()
    unique_pairs = []
    for parent, reply in sorted(
        pairs, key=lambda pr: (pr[0].get("date_iso") or "", pr[1].get("date_iso") or "")
    ):
        pid = parent.get("message_id") or parent.get("sha256")
        if pid in seen:
            continue
        seen.add(pid)
        unique_pairs.append((parent, reply))

    if not unique_pairs:
        click.echo("Keine passenden Paare gefunden.")
        return

    click.echo(f"Gefundene Paare: {len(unique_pairs)}")

    # 5) Langfuse: Dataset anlegen & Items schreiben
    lf = Langfuse()
    lf.create_dataset(name=dataset)

    created = 0
    for parent, reply in unique_pairs:
        item_id = parent.get("message_id") or parent.get("sha256")
        input_data = {
            "subject": parent.get("subject"),
            "from": parent.get("from"),
            "to": parent.get("to"),
            "cc": parent.get("cc"),
            "date": parent.get("date_iso"),
            "body": parent.get("body"),
            "source_path": parent.get("path"),
        }
        expected_data = {
            "subject": reply.get("subject"),
            "from": reply.get("from"),
            "to": reply.get("to"),
            "cc": reply.get("cc"),
            "date": reply.get("date_iso"),
            "body": reply.get("body"),
            "source_path": reply.get("path"),
        }
        metadata = {
            "thread_parent_message_id": parent.get("message_id"),
            "reply_message_id": reply.get("message_id"),
        }

        if dry_run:
            preview = {
                "datasetName": dataset,
                "id": item_id,
                "input": input_data,
                "expected": expected_data,
            }
            click.echo(json.dumps(preview, ensure_ascii=False)[:600] + " …")
        else:
            lf.create_dataset_item(
                dataset_name=dataset,
                id=item_id,
                input=input_data,
                expected_output=expected_data,
                metadata=metadata,
            )
        created += 1
        if max_items and created >= max_items:
            break

    click.echo(
        f"{'[DRY RUN] ' if dry_run else ''}Fertig: {created} Items in Dataset '{dataset}' erstellt."
    )


if __name__ == "__main__":
    main()  # type: ignore
