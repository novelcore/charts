#!/usr/bin/env bash
# Import check of each step image (PRD 2649 F-76). ml-ci-build builds each changed step (build-push), then imports
# the step's code inside the image it just pushed (import-check), before patch-images records the image for runs.
#   - rendered-chart assertions: the wiring, the pod (the built image by digest, no credentials), the script;
#   - build-push EXECUTED with a stub kaniko: the image the check runs is the run's registry + digest;
#   - files/import_check.py itself: test_import_check.py (pytest; run below).
# Usage (repo root):
#
#   bash charts/custom/kubecore-ci-workflows/tests/import-check/run.sh
#
# Needs helm, yq v4, python3 + pytest. Exit status is the number of failed assertions.
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
CHART="${HERE}/../.."
FAILED=0
PASSED=0
check() { # check DESCRIPTION EXPECTED ACTUAL
  if [ "$2" = "$3" ]; then PASSED=$((PASSED + 1)); echo "PASS: $1"
  else FAILED=$((FAILED + 1)); echo "FAIL: $1"; echo "  expected: $2"; echo "  actual:   $3"; fi
}
has() { # has DESCRIPTION NEEDLE HAYSTACK
  case "$3" in *"$2"*) PASSED=$((PASSED + 1)); echo "PASS: $1" ;;
  *) FAILED=$((FAILED + 1)); echo "FAIL: $1"; echo "  missing: $2"; echo "  in:      $(printf '%s' "$3" | head -c 600)" ;; esac
}

TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
ON="$TMP/on.yaml"; OFF="$TMP/off.yaml"
helm template t "$CHART" --set github.org=acme > "$ON" || { echo "FAIL: helm template"; exit 1; }
helm template t "$CHART" --set github.org=acme --set importCheck.enabled=false > "$OFF" || { echo "FAIL: helm template (off)"; exit 1; }

T='select(.kind == "ClusterWorkflowTemplate" and .metadata.name == "ml-ci-build") | .spec.templates[]'
tmpl() { yq "${T} | select(.name == \"$2\") | $3" "$1"; }

# ── wiring ───────────────────────────────────────────────────────────────────
check "ml-ci-run: the matrix step is still named build-push" "build-push" \
  "$(tmpl "$ON" ml-ci-run '.steps[][] | select(.withParam != null) | .name')"
check "ml-ci-run: each changed step is built, then checked" "build-and-check" \
  "$(tmpl "$ON" ml-ci-run '.steps[][] | select(.name == "build-push") | .template')"
check "ml-ci-run: the matrix is the changed steps" "{{steps.detect-steps.outputs.parameters.changed_steps}}" \
  "$(tmpl "$ON" ml-ci-run '.steps[][] | select(.name == "build-push") | .withParam')"
check "build-and-check: build-push, then import-check" "build-push import-check " \
  "$(tmpl "$ON" build-and-check '.steps[][] | .template' | tr '\n' ' ')"
check "build-and-check: the check runs the image build-push pushed" "{{steps.build-push.outputs.parameters.check_image}}" \
  "$(tmpl "$ON" build-and-check '.steps[][] | select(.name == "import-check") | .arguments.parameters[] | select(.name == "image") | .value')"
check "build-and-check: a step with no image to check (compose-and-validate) is skipped" \
  '"{{steps.build-push.outputs.parameters.check_image}}" != ""' \
  "$(tmpl "$ON" build-and-check '.steps[][] | select(.name == "import-check") | .when')"
# patch-images is the step group after the matrix: a failed check fails the group and nothing is recorded
check "patch-images comes after the build group" "build-push patch-images" \
  "$(tmpl "$ON" ml-ci-run '.steps[][] | .name' | grep -E '^(build-push|patch-images)$' | tr '\n' ' ' | sed 's/ $//')"
check "off: the matrix runs build-push alone, as before" "build-push" \
  "$(tmpl "$OFF" ml-ci-run '.steps[][] | select(.name == "build-push") | .template')"
check "off: no import-check template" "" "$(tmpl "$OFF" import-check '.name')"

# ── the check pod ────────────────────────────────────────────────────────────
check "import-check: runs the built image" "{{inputs.parameters.image}}" "$(tmpl "$ON" import-check '.container.image')"
check "import-check: python -c, as the step's own python" "python -c" "$(tmpl "$ON" import-check '.container.command | join(" ")')"
SCRIPT_RENDERED=$(tmpl "$ON" import-check '.container.args[0]')
check "import-check: the script is files/import_check.py, unchanged" "$(cat "$CHART/files/import_check.py")" "$SCRIPT_RENDERED"
check "import-check: no service-account token" "false" "$(tmpl "$ON" import-check '.automountServiceAccountToken')"
check "import-check: the executor's locked-down account" "hera-render-exec" "$(tmpl "$ON" import-check '.executor.serviceAccountName')"
check "import-check: no volume mounted (no token, no secret)" "null" "$(tmpl "$ON" import-check '.container.volumeMounts')"
check "import-check: env is the check's settings only" "KAOS_CHECK_PATH KAOS_CHECK_STEP KAOS_CHECK_TIMEOUT " \
  "$(tmpl "$ON" import-check '.container.env[].name' | sort | tr '\n' ' ')"
check "import-check: the timeout from values" "60" \
  "$(tmpl "$ON" import-check '.container.env[] | select(.name == "KAOS_CHECK_TIMEOUT") | .value')"
check "import-check: no privilege escalation" "false" "$(tmpl "$ON" import-check '.container.securityContext.allowPrivilegeEscalation')"
check "import-check: on the project's CI pool" "{{workflow.parameters.project_name}}" \
  "$(tmpl "$ON" import-check '.nodeSelector."platform.kubecore.io/project"')"
check "import-check: requests memory" "512Mi" "$(tmpl "$ON" import-check '.container.resources.requests.memory')"
check "import-check: a lost pod is tried again" "2" "$(tmpl "$ON" import-check '.retryStrategy.limit')"
check "import-check: the pod, pull included, has a deadline" "1800" "$(tmpl "$ON" import-check '.activeDeadlineSeconds')"

# ── build-push: the image the check runs ─────────────────────────────────────
check "build-push: outputs check_image" "/workspace/check-image" \
  "$(tmpl "$ON" build-push '.outputs.parameters[] | select(.name == "check_image") | .valueFrom.path')"
SRC=$(tmpl "$ON" build-push '.container.args[0]')
run_build() {  # run_build STEP WRITE_DIGEST REGISTRY_URL BUILD_REGISTRY_URL
  B=$(mktemp -d "$TMP/build-XXXXXX"); mkdir -p "$B/workspace/repo/steps/a" "$B/workspace/repo/config"
  printf 'FROM x\n' > "$B/workspace/repo/steps/a/Dockerfile"
  if [ "$2" = yes ]; then
    printf '#!/bin/sh\nfor a in "$@"; do case "$a" in --digest-file=*) printf sha256:abc > "${a#--digest-file=}";; esac; done\n' > "$B/executor"
  else printf '#!/bin/sh\nexit 0\n' > "$B/executor"; fi
  chmod +x "$B/executor"
  path=steps/a; [ "$1" = compose-and-validate ] && path=config
  printf '%s\n' "$SRC" | sed -e "s#/kaniko/executor#${B}/executor#g" -e "s#/workspace#${B}/workspace#g" \
      -e "s#{{inputs.parameters.step_name}}#$1#g" -e "s#{{inputs.parameters.step_path}}#${path}#g" \
      -e "s#{{inputs.parameters.image_tag}}#dev-v1#g" \
      -e "s#{{workflow.parameters.registry_url}}#$3#g" -e "s#{{workflow.parameters.build_registry_url}}#$4#g" \
      -e "s#{{workflow.parameters.image_repository}}#proj/app#g" -e "s#{{workflow.parameters.[a-z_]*}}#x#g" > "$B/build.sh"
  OUT=$(sh "$B/build.sh" 2>&1); RC=$?
  IMG=$(cat "$B/workspace/check-image" 2>/dev/null || echo MISSING)
}
run_build a yes node.reg:30500 zot.svc:5000
check "build-push: runs" "0" "$RC"
check "build-push: the check pulls by digest from the registry runs pull from" "node.reg:30500/proj/app@sha256:abc" "$IMG"
run_build a no node.reg:30500 zot.svc:5000
check "build-push: no digest written: the versioned tag of this build" "node.reg:30500/proj/app:a-dev-v1" "$IMG"
run_build a yes "" zot.svc:5000
check "build-push: no run registry given: the build registry" "zot.svc:5000/proj/app@sha256:abc" "$IMG"
run_build compose-and-validate yes node.reg:30500 zot.svc:5000
check "build-push: compose-and-validate is not checked here (its Dockerfile imports at build time)" "" "$IMG"

# ── {step}-latest moves only after the check (review I-4) ───────────────────
SRC_ON=$(tmpl "$ON" build-push '.container.args[0]'); SRC_OFF=$(tmpl "$OFF" build-push '.container.args[0]')
check "build-push: kaniko pushes no -latest tag (on)" "0" "$(printf '%s\n' "$SRC_ON" | grep -c 'destination="${LATEST_IMAGE}"')"
check "build-push: off: kaniko pushes -latest as before" "1" "$(printf '%s\n' "$SRC_OFF" | grep -c 'destination="${LATEST_IMAGE}"')"
PATCH=$(tmpl "$ON" patch-images '.container.args[0]')
check "off: no latest-after-check block" "0" "$(tmpl "$OFF" patch-images '.container.args[0]' | grep -c 'latest-after-check')"
# EXECUTED: the digest-pin block (auth, ACCEPT headers) followed by the latest-after-check block, against a stub curl
printf '%s\n' "$PATCH" | awk '/=+ digest-pin-on-build/{on=1} on' \
  | awk '/=+ latest-after-check/{seen=1} {print} seen && /^ *# =+$/{exit}' \
  | sed 's|/etc/registry-auth|${AUTH_DIR}|g; s|/tmp/latest\.|${LTMP}/latest.|g' > "$TMP/latest-block.sh"
check "patch-images: latest-after-check comes after digest-pin" "1" "$(grep -c 'latest-after-check (PRD 2649 F-76)' "$TMP/latest-block.sh")"
mkdir -p "$TMP/bin" "$TMP/auth" "$TMP/ltmp"; printf u > "$TMP/auth/username"; printf p > "$TMP/auth/password"
cat > "$TMP/bin/curl" <<'STUB'
#!/usr/bin/env bash
echo "$*" >> "$CALLS"
url="${!#}"; out=""; hdr=""; put=""; body=""
while [ $# -gt 0 ]; do case "$1" in -o) out=$2; shift;; -D) hdr=$2; shift;; -X) [ "$2" = PUT ] && put=1; shift;; --data-binary) body=${2#@}; shift;; esac; shift; done
case "$url" in
  */manifests/broken-*) exit 22 ;;
  */manifests/*-latest) [ -n "$put" ] && { cp "$body" "$PUT_DIR/$(basename "$url")"; exit 0; } ;;
  */manifests/*) [ -n "$out" ] && printf '{"manifest":"%s"}' "${url##*/}" > "$out"
                 [ -n "$hdr" ] && printf 'HTTP/1.1 200\r\nContent-Type: application/vnd.oci.image.manifest.v1+json\r\n\r\n' > "$hdr"
                 printf 'HTTP/1.1 200\r\nDocker-Content-Digest: sha256:%064d\r\n\r\n' 1 ;;
esac
STUB
chmod +x "$TMP/bin/curl"
printf '[{"name":"register","path":"steps/register"},{"name":"broken","path":"steps/broken"}]' > "$TMP/changed.json"
printf 'apiVersion: v1\nkind: ConfigMap\ndata:\n  register: reg.svc:5000/demo:register-t1\n' > "$TMP/images.yaml"
mkdir -p "$TMP/put"
sed 's|{{workflow.parameters.build_registry_url}}|reg.svc:5000|' "$TMP/latest-block.sh" > "$TMP/latest-run.sh"
LOUT=$(PATH="$TMP/bin:$PATH" CALLS="$TMP/calls" PUT_DIR="$TMP/put" AUTH_DIR="$TMP/auth" LTMP="$TMP/ltmp" \
  IMAGES_PATH="$TMP/images.yaml" IMAGE_REPO=demo IMAGE_TAG=t1 CHANGED_JSON="$TMP/changed.json" sh -e "$TMP/latest-run.sh" 2>&1)
check "latest-after-check: register-latest is the checked image's manifest, unchanged" '{"manifest":"register-t1"}' "$(cat "$TMP/put/register-latest" 2>/dev/null)"
has "latest-after-check: PUT with the manifest's own media type" "Content-Type: application/vnd.oci.image.manifest.v1+json" "$(cat "$TMP/calls")"
has "latest-after-check: a move that fails is a warning" "WARN latest-after-check: broken-latest not moved" "$LOUT"
check "latest-after-check: nothing is PUT for the step that could not be read" "" "$(ls "$TMP/put" | grep broken)"

# ── the run report: the failed check's own line, not its retry node's ───────
MSGLINE=$(tmpl "$ON" report '.container.args[0]' | grep 'MSG=$(jq')
printf '%s' '[{"displayName":"import-check","message":"retryStrategy.expression evaluated to false","podName":""},
  {"displayName":"import-check(0)","message":"Step register cannot start: No module named '"'"'pandas'"'"'","podName":"wf-import-check-1"}]' > "$TMP/failures.json"
MSG=$(STEP=import-check POD=wf-import-check-1; eval "$(printf '%s' "$MSGLINE" | sed "s#/tmp/failures.json#$TMP/failures.json#")"; printf '%s' "$MSG")
check "report: a retried step's failure shows its pod's message" "Step register cannot start: No module named 'pandas'" "$MSG"
printf '%s' '[{"displayName":"render","message":"exit code 1","podName":"other"}]' > "$TMP/failures.json"
MSG=$(STEP=render POD=gone; eval "$(printf '%s' "$MSGLINE" | sed "s#/tmp/failures.json#$TMP/failures.json#")"; printf '%s' "$MSG")
check "report: no pod node: the step's node, as before" "exit code 1" "$MSG"

# ── the script ───────────────────────────────────────────────────────────────
if python3 -m pytest -q "$HERE/test_import_check.py"; then PASSED=$((PASSED + 1)); echo "PASS: test_import_check.py"
else FAILED=$((FAILED + 1)); echo "FAIL: test_import_check.py"; fi

echo "passed: ${PASSED}, failed: ${FAILED}"
exit "$FAILED"
