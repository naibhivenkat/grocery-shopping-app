"""Minimum-cost Artifact Registry cleanup for Cloud Run backend images.

Retains:
1. The image digest for the deployment currently being executed.
2. The image digest(s) referenced by currently serving Cloud Run revision(s)
   (traffic > 0%, latestReadyRevisionName, and active service template).
3. Exactly ONE previous ready Cloud Run revision image for rollback.
4. The `latest` tag if it does not already point to a retained digest.

Deletes all other unused images and obsolete tags unless dry-run mode is
enabled. Uses the existing authenticated `gcloud` CLI context and never
hardcodes project IDs, repository names, or credentials.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile


def load_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def run_gcloud_json(cmd):
    try:
        res = subprocess.run(cmd, check=False, capture_output=True, text=True)
    except FileNotFoundError:
        print("::warning::gcloud executable not found on PATH; skipping cleanup safely.", file=sys.stderr)
        return None
    if res.returncode != 0:
        err = (res.stderr or "").strip()
        if len(err) > 500:
            err = err[:500] + "... (truncated)"
        if err:
            print(f"::warning::gcloud command exited {res.returncode}: {err}", file=sys.stderr)
        else:
            print(f"::warning::gcloud command exited {res.returncode} with no stderr output.", file=sys.stderr)
        return None
    return res.stdout


def parse_dry_run(raw_value, default_dry_run):
    """Parse CLEANUP_DRY_RUN strictly so invalid values can never enable deletion."""
    if raw_value is None or str(raw_value).strip() == "":
        return str(default_dry_run).strip().lower() == "true"
    normalized = str(raw_value).strip().lower()
    if normalized == "true":
        return True
    if normalized == "false":
        return False
    raise ValueError(
        f"Invalid CLEANUP_DRY_RUN value {raw_value!r}; expected 'true' or 'false' (case-insensitive)."
    )


def fetch_metadata(service_name, region, project_id, image_path, metadata_dir):
    service_path = os.path.join(metadata_dir, "cr_service.json")
    revisions_path = os.path.join(metadata_dir, "cr_revisions.json")
    images_path = os.path.join(metadata_dir, "ar_images.json")

    service_raw = run_gcloud_json(
        [
            "gcloud", "run", "services", "describe", service_name,
            f"--region={region}", f"--project={project_id}", "--format=json",
        ]
    )
    if service_raw is None:
        print("::warning::Failed to query Cloud Run service; skipping cleanup safely.")
        return None
    with open(service_path, "w", encoding="utf-8") as fh:
        fh.write(service_raw)

    revisions_raw = run_gcloud_json(
        [
            "gcloud", "run", "revisions", "list",
            f"--service={service_name}", f"--region={region}", f"--project={project_id}", "--format=json",
        ]
    )
    if revisions_raw is None:
        print("::warning::Failed to list Cloud Run revisions; skipping cleanup safely.")
        return None
    with open(revisions_path, "w", encoding="utf-8") as fh:
        fh.write(revisions_raw)

    images_raw = run_gcloud_json(
        [
            "gcloud", "artifacts", "docker", "images", "list", image_path,
            f"--project={project_id}", "--include-tags", "--format=json",
        ]
    )
    if images_raw is None:
        print("::warning::Failed to list Artifact Registry images; skipping cleanup safely.")
        return None
    with open(images_path, "w", encoding="utf-8") as fh:
        fh.write(images_raw)

    return service_path, revisions_path, images_path


def cleanup_images(
    region,
    project_id,
    repo,
    image_name,
    service_name,
    current_sha,
    deployed_digest_raw,
    dry_run,
    service=None,
    revisions=None,
    images=None,
    run_delete=None,
):
    image_path = f"{region}-docker.pkg.dev/{project_id}/{repo}/{image_name}"

    if service is None or revisions is None or images is None:
        with tempfile.TemporaryDirectory() as tmpdir:
            paths = fetch_metadata(service_name, region, project_id, image_path, tmpdir)
            if paths is None:
                return 0
            try:
                service = load_json(paths[0])
                revisions = load_json(paths[1])
                images = load_json(paths[2])
            except Exception as exc:
                print(f"::warning::Invalid JSON metadata ({exc}); skipping cleanup safely.")
                return 0

    if (
        not isinstance(service, dict)
        or not isinstance(revisions, list)
        or not revisions
        or not isinstance(images, list)
        or not images
    ):
        print("::warning::Missing or empty Cloud Run/Artifact Registry metadata; skipping cleanup safely.")
        return 0

    # Map Artifact Registry digests <-> tags (deduplicated by digest)
    digest_to_tags = {}
    tag_to_digest = {}
    for item in images:
        version = item.get("version") or ""
        digest = version.split("/")[-1] if "/" in version else version
        if not digest.startswith("sha256:"):
            continue
        tags = sorted({t for t in (item.get("tags") or []) if isinstance(t, str) and t})
        digest_to_tags[digest] = tags
        for t in tags:
            tag_to_digest[t] = digest

    def resolve_digest(image_ref, explicit_digest=""):
        if explicit_digest and explicit_digest.startswith("sha256:"):
            return explicit_digest
        if not image_ref:
            return None
        if "@sha256:" in image_ref:
            return "sha256:" + image_ref.split("@sha256:", 1)[1]
        if ":" in image_ref.rsplit("/", 1)[-1]:
            tag = image_ref.rsplit(":", 1)[1]
            return tag_to_digest.get(tag)
        return None

    # 1. Currently deploying image digest
    deploying_digest = None
    if "@" in deployed_digest_raw:
        deploying_digest = deployed_digest_raw.split("@", 1)[1]
    elif current_sha:
        deploying_digest = tag_to_digest.get(current_sha)

    # 2. Currently serving Cloud Run revision(s) from traffic + latestReadyRevisionName
    svc_status = service.get("status") or {}
    serving_rev_names = {
        t.get("revisionName")
        for t in (svc_status.get("traffic") or [])
        if t.get("revisionName") and (t.get("percent") or 0) > 0
    }
    if svc_status.get("latestReadyRevisionName"):
        serving_rev_names.add(svc_status["latestReadyRevisionName"])

    def rev_ready(rev):
        for cond in (rev.get("status") or {}).get("conditions") or []:
            if cond.get("type") == "Ready":
                return cond.get("status") == "True"
        return True

    def rev_digest(rev):
        containers = (rev.get("spec") or {}).get("containers") or []
        img = containers[0].get("image", "") if containers else ""
        return resolve_digest(img, (rev.get("status") or {}).get("imageDigest") or "")

    # Sort revisions newest-first by creationTimestamp
    sorted_revs = sorted(
        revisions,
        key=lambda r: (r.get("metadata") or {}).get("creationTimestamp") or "",
        reverse=True,
    )

    retained_digests = set()
    if deploying_digest:
        retained_digests.add(deploying_digest)

    # Add currently serving Cloud Run template & serving revision digests
    for c in (service.get("spec") or {}).get("template", {}).get("spec", {}).get("containers", []) or []:
        d = resolve_digest(c.get("image", ""))
        if d:
            retained_digests.add(d)

    serving_digests = set()
    for rev in sorted_revs:
        rname = (rev.get("metadata") or {}).get("name")
        if rname in serving_rev_names:
            d = rev_digest(rev)
            if d:
                serving_digests.add(d)
                retained_digests.add(d)

    # 3. Retain exactly ONE previous successful deployment image for rollback
    previous_digest = None
    for rev in sorted_revs:
        rname = (rev.get("metadata") or {}).get("name")
        if rname in serving_rev_names or not rev_ready(rev):
            continue
        d = rev_digest(rev)
        if d and d not in retained_digests:
            previous_digest = d
            retained_digests.add(d)
            break

    # 4. Retain `latest` only if it does not already point to a retained digest
    latest_digest = tag_to_digest.get("latest")
    if not latest_digest:
        latest_shared = False
        latest_status = "absent"
    elif latest_digest in retained_digests:
        latest_shared = True
        latest_status = "shared"
    else:
        latest_shared = False
        latest_status = "retained_unshared"
        retained_digests.add(latest_digest)

    if not retained_digests:
        print("::warning::Retained digest set is empty; refusing to delete any images.")
        return 0

    # Report older Cloud Run revisions whose images will no longer be available for rollback
    for rev in sorted_revs:
        rname = (rev.get("metadata") or {}).get("name") or "unknown"
        d = rev_digest(rev)
        if d and d not in retained_digests:
            print(
                f"::notice::Older Cloud Run revision {rname} ({d}) is outside retention; "
                f"rollback to {rname} will no longer be possible."
            )

    candidates = [d for d in digest_to_tags if d not in retained_digests]
    print(
        f"Retention summary: dry_run={dry_run} total={len(digest_to_tags)} retained={len(retained_digests)} "
        f"(serving={len(serving_digests)}, previous={1 if previous_digest else 0}, "
        f"latest_shared={latest_shared}, latest_status={latest_status}) "
        f"delete_candidates={len(candidates)}"
    )

    for digest in sorted(retained_digests):
        if digest in digest_to_tags:
            print(f"Retaining image {image_path}@{digest} (tags={digest_to_tags[digest]})")

    if run_delete is None:
        def run_delete(target):
            return subprocess.run(
                [
                    "gcloud", "artifacts", "docker", "images", "delete",
                    target, "--project", project_id, "--quiet", "--delete-tags",
                ],
                check=False,
            ).returncode

    failed = []
    for digest in candidates:
        target = f"{image_path}@{digest}"
        tags = digest_to_tags[digest]
        if dry_run:
            print(f"[DRY-RUN] Would delete {target} (tags={tags})")
            continue
        print(f"Deleting unused image {target} (tags={tags})")
        if run_delete(target) != 0:
            failed.append(target)

    if failed:
        print(f"::error::Failed to delete {len(failed)} Artifact Registry image(s): {failed}")
        return 1

    return 0


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Clean up unused Artifact Registry backend images.")
    parser.add_argument("--region", default=os.environ.get("REGION", ""))
    parser.add_argument("--project-id", default=os.environ.get("PROJECT_ID", ""))
    parser.add_argument("--repo", default=os.environ.get("REPO", ""))
    parser.add_argument("--image-name", default=os.environ.get("IMAGE_NAME", ""))
    parser.add_argument("--service-name", default=os.environ.get("SERVICE_NAME", ""))
    parser.add_argument("--current-sha", default=os.environ.get("CURRENT_SHA", ""))
    parser.add_argument("--deployed-digest", default=os.environ.get("DEPLOYED_DIGEST", ""))
    parser.add_argument(
        "--default-dry-run",
        choices=["true", "false"],
        default="true",
        help="Fallback dry-run value if CLEANUP_DRY_RUN is unset.",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    missing = [
        name
        for name, value in [
            ("REGION", args.region),
            ("PROJECT_ID", args.project_id),
            ("REPO", args.repo),
            ("IMAGE_NAME", args.image_name),
            ("SERVICE_NAME", args.service_name),
        ]
        if not value
    ]
    if missing:
        print(f"::error::Missing required cleanup configuration: {', '.join(missing)}")
        return 1

    try:
        dry_run = parse_dry_run(os.environ.get("CLEANUP_DRY_RUN"), args.default_dry_run)
    except ValueError as exc:
        print(f"::error::{exc}")
        return 1

    return cleanup_images(
        region=args.region,
        project_id=args.project_id,
        repo=args.repo,
        image_name=args.image_name,
        service_name=args.service_name,
        current_sha=args.current_sha.strip(),
        deployed_digest_raw=args.deployed_digest.strip(),
        dry_run=dry_run,
    )


if __name__ == "__main__":
    sys.exit(main())
