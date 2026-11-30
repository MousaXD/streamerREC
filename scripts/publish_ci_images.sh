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
[[ "$GITHUB_ACTIONS" == true && "$GITHUB_EVENT_NAME" == workflow_dispatch ]]
[[ "$GITHUB_REF" == refs/heads/main && "$GITHUB_SHA" =~ ^[0-9a-f]{40}$ ]]
[[ "$RELEASE_VERSION" =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]
[[ ${#RELEASE_VERSION} -le 128 ]]
[[ "$GITHUB_REPOSITORY" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]

base="ghcr.io/${GITHUB_REPOSITORY,,}"
images=("$base" "$base-egress" "$base-ingress" "$base-signer")
sha_tag="sha-$GITHUB_SHA"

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
for image in "${images[@]}"; do
    local_ids["$image"]=$(inspect_candidate "$image:$RELEASE_VERSION")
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
    printf '{"schema":1,"revision":"%s","version":"%s","images":[' "$GITHUB_SHA" "$RELEASE_VERSION"
    separator=''
    for image in "${images[@]}"; do
        printf '%s{"repository":"%s","digest":"%s","builder_image_id":"%s"}' \
            "$separator" "$image" "${published_digests[$image]}" "${local_ids[$image]}"
        separator=','
    done
    printf ']}\n```\n'
} >> "$GITHUB_STEP_SUMMARY"
