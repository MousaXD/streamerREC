#!/usr/bin/env bash
# Run only in the explicitly dispatched release job, after CI and license gates.
set -euo pipefail

: "${GITHUB_ACTIONS:?GitHub Actions runner required}"
: "${GITHUB_EVENT_NAME:?GitHub Actions event required}"
: "${GITHUB_REF:?GitHub Actions ref required}"
: "${GITHUB_REPOSITORY:?GitHub repository required}"
: "${GITHUB_SHA:?GitHub commit required}"
: "${GITHUB_STEP_SUMMARY:?GitHub summary path required}"
: "${RELEASE_VERSION:?Release version required}"
: "${RELEASE_EVIDENCE_FILE:?Verified publication evidence required}"
: "${REVIEWED_INVENTORY_SHA256:?Reviewed inventory digest required}"
[[ "$GITHUB_ACTIONS" == true && "$GITHUB_EVENT_NAME" == workflow_dispatch ]]
[[ "$GITHUB_REF" == refs/heads/main && "$GITHUB_SHA" =~ ^[0-9a-f]{40}$ ]]
[[ "$RELEASE_VERSION" =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]
[[ ${#RELEASE_VERSION} -le 128 ]]
[[ "$GITHUB_REPOSITORY" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]
[[ "$REVIEWED_INVENTORY_SHA256" =~ ^[0-9a-f]{64}$ ]]

base="ghcr.io/${GITHUB_REPOSITORY,,}"
images=("$base" "$base-egress" "$base-ingress" "$base-signer")
sha_tag="sha-$GITHUB_SHA"

# Bind the tags about to be pushed to the same local immutable image IDs
# inspected by the publication evidence step. No registry access on mismatch.
evidence_ids=$(python3 - "$RELEASE_EVIDENCE_FILE" "$GITHUB_SHA" "$REVIEWED_INVENTORY_SHA256" <<'PY'
import json, pathlib, re, sys
path = pathlib.Path(sys.argv[1])
if path.is_symlink() or not path.is_file():
    raise SystemExit('Invalid publication evidence file')
with path.open('rb') as stream:
    raw = stream.read(8193)
if len(raw) > 8192:
    raise SystemExit('Publication evidence exceeds limit')
data = json.loads(raw)
if (type(data.get('schema')) is not int or data['schema'] != 1
        or data.get('revision') != sys.argv[2]
        or data.get('reviewed_inventory_sha256') != sys.argv[3]
        or not re.fullmatch(r'[0-9a-f]{64}', str(data.get('publication_inventory_sha256', '')))):
    raise SystemExit('Unverified publication evidence identity')
kinds = ('recorder', 'egress', 'ingress', 'signer')
ids = data.get('image_ids')
if (not isinstance(ids, dict) or set(ids) != set(kinds)
        or any(not re.fullmatch(r'sha256:[0-9a-f]{64}', str(v)) for v in ids.values())):
    raise SystemExit('Incomplete publication image evidence')
print('\n'.join(ids[kind] for kind in kinds))
PY
)
mapfile -t reviewed_ids <<< "$evidence_ids"

assert_absent() {
    local ref=$1 output
    if output=$(docker manifest inspect "$ref" 2>&1); then
        printf 'Refusing to replace existing image tag: %s\n' "$ref" >&2
        return 1
    fi
    # An authentication, DNS, transport, or server error does not establish
    # absence. Fail closed instead of potentially overwriting a release tag.
    if [[ "$output" != *'manifest unknown'* && "$output" != *'no such manifest'* && "$output" != *'MANIFEST_UNKNOWN'* ]]; then
        printf 'Cannot establish that image tag is absent: %s\n' "$ref" >&2
        return 1
    fi
}

# Validate every local candidate before contacting the registry. Record exact
# identities, not just a tag or an OCI revision label by itself.
declare -A local_ids published_digests
inspect_candidate() {
    local ref=$1 identity id revision version source
    identity=$(docker image inspect --format '{{.Id}}|{{index .Config.Labels "org.opencontainers.image.revision"}}|{{index .Config.Labels "org.opencontainers.image.version"}}|{{index .Config.Labels "org.opencontainers.image.source"}}' "$ref")
    IFS='|' read -r id revision version source <<< "$identity"
    [[ "$id" =~ ^sha256:[0-9a-f]{64}$ && "$revision" == "$GITHUB_SHA" && "$version" == "$RELEASE_VERSION" && "$source" == "https://github.com/$GITHUB_REPOSITORY" ]] || {
        printf 'Unverified local candidate identity or provenance: %s\n' "$ref" >&2
        return 1
    }
    printf '%s\n' "$id"
}
for i in "${!images[@]}"; do
    image=${images[$i]}
    local_ids["$image"]=$(inspect_candidate "$image:$RELEASE_VERSION")
    [[ "${local_ids[$image]}" == "${reviewed_ids[$i]}" ]] || {
        printf 'Local candidate differs from verified publication evidence: %s\n' "$image" >&2
        exit 1
    }
done
for image in "${images[@]}"; do
    assert_absent "$image:$RELEASE_VERSION"
    assert_absent "$image:$sha_tag"
done

printf '### Image publication for `%s`\n\nUse the immutable digest references below.\n\n' "$GITHUB_SHA" >> "$GITHUB_STEP_SUMMARY"
for image in "${images[@]}"; do
    [[ $(inspect_candidate "$image:$RELEASE_VERSION") == "${local_ids[$image]}" ]]
    docker tag "${local_ids[$image]}" "$image:$sha_tag"
    [[ $(inspect_candidate "$image:$sha_tag") == "${local_ids[$image]}" ]]
    version_output=$(docker push "$image:$RELEASE_VERSION")
    printf '%s\n' "$version_output"
    digest=$(sed -nE 's/.*digest: (sha256:[0-9a-f]{64}) .*/\1/p' <<< "$version_output")
    [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
    # Record even a partial publication so an interrupted run is auditable.
    printf -- '- `%s@%s` (version tag `%s`)\n' "$image" "$digest" "$RELEASE_VERSION" >> "$GITHUB_STEP_SUMMARY"
    sha_output=$(docker push "$image:$sha_tag")
    printf '%s\n' "$sha_output"
    sha_digest=$(sed -nE 's/.*digest: (sha256:[0-9a-f]{64}) .*/\1/p' <<< "$sha_output")
    [[ "$sha_digest" == "$digest" ]]
    published_digests["$image"]=$digest
done
# A complete machine-readable manifest exists only if all eight pushes and
# digest comparisons succeeded. The earlier per-image lines record partial
# publication without presenting it as a complete release.
{
    printf '\nComplete release manifest (registry manifest digests, not local image IDs):\n\n```json\n'
    printf '{"schema":1,"revision":"%s","version":"%s","reviewed_inventory_sha256":"%s","images":[' "$GITHUB_SHA" "$RELEASE_VERSION" "$REVIEWED_INVENTORY_SHA256"
    separator=''
    for image in "${images[@]}"; do
        printf '%s{"repository":"%s","digest":"%s","builder_image_id":"%s"}' \
            "$separator" "$image" "${published_digests[$image]}" "${local_ids[$image]}"
        separator=','
    done
    printf ']}\n```\n'
} >> "$GITHUB_STEP_SUMMARY"
