"""A family's additional documents (app notes, package outlines, errata) as files.

A PDF put under parts/<family>/documents/ is `new`, and a push uploads it to the
workspace. While the server digitises it the PDF stays where it was dropped; the
pull that brings its text replaces it with documents/<pdf name>/. Removing that
whole folder removes the document on the next push.

Where a document sits says who sees it: documents/ is this workspace, documents/public/
the public library too. Moving its folder from one to the other removes it and uploads
its PDF again.

State: `documents` {folder: document uuid} of the pulled ones, `uploads`
{path: {document, error?}} of the PDFs pushed and not digitised yet.
"""
import shutil

from .http import ApiError

DOCUMENTS = "documents"
PUBLIC = "public"
PDF = ".pdf"


def _uploads(repo):
    return repo.state.setdefault("uploads", {})


def _pulled(repo):
    return repo.state.setdefault("documents", {})


def _kept_pdfs(repo):
    """The PDFs the server put into the working copy."""
    return [f"{folder}/{pdf['name']}" for folder, pdf in (repo.state.get("pdfs") or {}).items()]


def _family(path):
    return path.split(f"/{DOCUMENTS}/", 1)[0]


def is_public(path):
    return f"/{DOCUMENTS}/{PUBLIC}/" in path


def _moved_to(repo, folder):
    """The folder a removed document was moved to, documents/ <-> documents/public/, or None."""
    name = folder.rsplit("/", 1)[-1]
    other = "/".join([_family(folder), DOCUMENTS, *([] if is_public(folder) else [PUBLIC]), name])
    return other if other not in _pulled(repo) and repo.working(other).is_dir() else None


def _new(repo):
    """The PDFs in documents/ or documents/public/, or in a folder of it, that neither a pull nor a push knows."""
    # case-insensitively: on Windows and macOS X.PDF and the server's X.pdf are one file
    known = {path.lower() for path in [*_uploads(repo), *_kept_pdfs(repo)]}
    found = []
    for pattern in ("*", "*/*", f"{PUBLIC}/*/*"):
        found += [p.relative_to(repo.root).as_posix() for p in repo.root.glob(f"parts/*/{DOCUMENTS}/{pattern}")
                  if p.suffix.lower() == PDF and not p.name.startswith(".") and p.is_file()]
    return sorted(path for path in found if path.lower() not in known)


def _removed(repo):
    """The pulled documents whose whole folder was removed. A missing family folder is no
    request to remove its documents, nor is a document dsmd.toml keeps out of the working copy."""
    held = {*repo.state.get("datasheets", {}), *(repo.state.get("pdfs") or {})}
    return sorted(folder for folder in _pulled(repo) if folder in held
                  and not repo.working(folder).exists() and repo.working(_family(folder)).is_dir())


def status(repo):
    """[{path, state, error?}]: `new`, `deleted` (both pushed), `digitising`, `failed`."""
    rows = [{"path": path, "state": "new"} for path in _new(repo)]
    rows += [{"path": folder, "state": "deleted"} for folder in _removed(repo)]
    for path, upload in sorted(_uploads(repo).items()):
        if not repo.working(path).exists():
            rows.append({"path": path, "state": "deleted"})
        elif upload.get("error"):
            rows.append({"path": path, "state": "failed", "error": upload["error"]})
        else:
            rows.append({"path": path, "state": "digitising"})
    return rows


def to_push(rows):
    return [row for row in rows if row["state"] in ("new", "deleted")]


def _member(repo, path):
    """The uuid of the part a document is attached through (it belongs to the whole family):
    for a public one, a part that is linked to a public part."""
    family = _family(path)
    members = {uuid: entry["path"] for uuid, entry in repo.parts().items() if entry["path"].rsplit("/", 1)[0] == family}
    if not members:
        raise ApiError(f"{family} is not a family of this working copy; put the PDF in the "
                       f"{DOCUMENTS}/ folder of one (dsmd pull may have renamed it)")
    if not is_public(path):
        return next(iter(members))
    linked = next((uuid for uuid, part in members.items() if repo.part_yaml(part).get("public_uuid")), None)
    if linked is None:
        raise ApiError(f"no part of {family} is in the public library, so its documents cannot be public; "
                       f"put the PDF in {family}/{DOCUMENTS}/")
    return linked


def _check(repo, path):
    """Refuse what the server would, before anything is sent or removed. Returns the part to attach it to."""
    with open(repo.working(path), "rb") as fh:
        if b"%PDF-" not in fh.read(1024):
            raise ApiError("not a PDF")
    return _member(repo, path)


def _upload(repo, client, path, rerun):
    """Attach one PDF to its family; `rerun`: and have its parts read again. Returns the document."""
    part, target, public = _check(repo, path), repo.working(path), is_public(path)
    presigned = client.post("/workspace/components/presign/", {
        "files": [{"filename": target.name, "size": target.stat().st_size}], "is_public": public})["files"][0]
    client.put_file(presigned["url"], target, presigned["headers"])
    return client.post(f"/workspace/components/{part}/documents/",
                       {"document_key": presigned["key"], "filename": target.name, "make_public": public,
                        **({"rerun_extraction": True} if rerun else {})})


def push(repo, client, rows, result, say, rerun=False):
    """Remove the deleted documents and upload the new PDFs, one by one; the state is saved
    after each, so a push that stops does not upload one twice. Removals go first: the server
    drops a PDF its family still holds, which a moved one would be."""
    held = {}           # {the folder a document was moved to: why it could not leave the old one}
    for row in sorted(rows, key=lambda row: row["state"] == "new"):
        path = row["path"]
        line = {"path": path, "errors": []}
        moved = _moved_to(repo, path) if row["state"] == "deleted" and path in _pulled(repo) else None
        try:
            if row["state"] == "new":
                if path.rsplit("/", 1)[0] in held:
                    raise ApiError(held[path.rsplit("/", 1)[0]])
                say(f"Uploading {path}...")
                added = _upload(repo, client, path, rerun)
                _uploads(repo)[path] = {"document": added["uuid"]}
                line.update(document="uploaded", public=is_public(path))
                if rerun:           # an older server ignores it
                    line["rerun"] = bool(added.get("rerun_requested"))
            else:
                if moved:
                    _check_move(repo, rows, moved)
                    text = repo.read(repo.base(repo.sheet(path)))
                _remove(repo, client, path)
                if moved:
                    _clear(repo, moved, text)
                line["document"] = "removed"
        except (ApiError, OSError) as exc:
            if moved:
                held[moved] = f"{path} was not removed, so its PDF was not uploaded again"
            result["rejected"].append({"path": path, "errors": [{"error": str(exc)}]})
            continue
        result["applied"].append(line)
        repo.save()


def _check_move(repo, rows, folder):
    pdf = next((row["path"] for row in rows if row["state"] == "new" and row["path"].rsplit("/", 1)[0] == folder), None)
    if pdf is None:
        raise ApiError(f"moved to {folder}, which has no PDF to upload again; put it there (or delete that "
                       "folder too, to remove the document)")
    _check(repo, pdf)


def _clear(repo, folder, text):
    """Leave a moved document's PDF alone in its folder: the server digitises it again. Text
    edited since the last pull stays beside it as .local."""
    shutil.rmtree(repo.working(folder) / "images", ignore_errors=True)
    for sheet in repo.working(folder).glob("*.md"):
        if repo.read(sheet) == text:
            sheet.unlink()
        else:
            sheet.replace(sheet.with_name(sheet.name + ".local"))


def _remove(repo, client, path):
    part = _member(repo, f"{_family(path)}/{DOCUMENTS}/")      # any part of the family reaches it
    upload = _uploads(repo).get(path)
    document = upload["document"] if upload else _pulled(repo)[path]
    try:
        client.delete(f"/workspace/components/{part}/documents/{document}/")
    except ApiError as exc:
        if exc.status != 404:
            raise
        if not upload:      # an older server lists a public document by its public row only
            raise ApiError("the server does not let dsmd remove this public document; "
                           "dsmd restore brings it back") from None
        # an upload the server dropped or someone removed: gone either way
    if upload:
        del _uploads(repo)[path]
        return
    repo.remove(repo.sheet(path))
    for kept in ("datasheets", "sheet_names", "pdfs", "documents"):
        repo.state.get(kept, {}).pop(path, None)


def pulled(repo, manifest, report):
    """After a pull wrote the server's documents: remember them, and settle the uploads the
    server has digitised, given up on or dropped."""
    listed = manifest.get("documents") or {}
    repo.state["documents"] = {folder: doc.get("attached") or doc["document"] for folder, doc in listed.items()}
    ready = set(repo.state["documents"].values())
    pending = manifest.get("documents_pending")
    waiting = {doc["document"]: doc for doc in (pending or {}).values()}
    for path, upload in list(_uploads(repo).items()):
        document = upload["document"]
        if document in waiting:
            if waiting[document]["status"] == "failed":
                upload["error"] = waiting[document].get("error") or "the PDF could not be digitised"
                report["warnings"].append(f"{path} was not digitised: {upload['error']}")
            else:
                upload.pop("error", None)
            continue
        if document not in ready:
            if pending is None:         # a server that does not list them
                continue
            report["warnings"].append(f"{path}: the server no longer has this upload (the family already holds "
                                      "the same PDF, or someone removed it); removed here too")
        del _uploads(repo)[path]
        target = repo.working(path)
        kept = [repo.working(p) for p in _kept_pdfs(repo)]
        if target.exists() and not any(k.exists() and k.samefile(target) for k in kept):
            repo.remove(path)


def restore(repo, folder):
    """Have the next pull download a removed document's figures and PDF again."""
    if folder in repo.state.get("datasheets", {}):
        repo.state["datasheets"][folder] = None
    (repo.state.get("pdfs") or {}).pop(folder, None)
