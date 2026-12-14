#!/usr/bin/env bash
# Behavioural test of the step-image import check (PRD 2649 F-76) on a REAL Argo Workflows controller (v4.0.6, the
# pools' version) in a throwaway kind cluster, against REAL step images built here with docker. Usage (repo root;
# needs kind, docker, helm, yq v4, kubectl, jq):
#
#   bash charts/custom/kubecore-ci-workflows/tests/import-check/kind/run.sh [outdir]
#
# The rendered `build-and-check` and `import-check` templates of ml-ci-build run UNCHANGED; only build-push is a stub
# that "pushes" a local image and outputs it as check_image, as the real one does. Proves, for a step image that
# lacks pandas which `import mlflow.sklearn` needs (F-75) and the same image with pandas:
#  1. the broken image fails the build item, and the failed node's message names the step, the module and the package;
#  2. the fixed image passes and main() is never called;
#  3. a build item with no image to check (compose-and-validate: check_image "") skips the check.
# Uses its own kubeconfig; never touches another cluster. Exit status = failed asserts.
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
CHART="${HERE}/../../.."
OUT="${1:-/tmp/import-check-evidence}"; mkdir -p "$OUT"
export KUBECONFIG="${KUBECONFIG_KIND:-/tmp/kind-import-check.kube}"
K="kubectl -n argo"
FAILED=0; PASSED=0
ok() { if [ "$1" = "$2" ]; then PASSED=$((PASSED+1)); echo "PASS: $3"; else FAILED=$((FAILED+1)); echo "FAIL: $3 (expected '$2', got '$1')"; fi; }
has() { case "$1" in *"$2"*) PASSED=$((PASSED+1)); echo "PASS: $3" ;; *) FAILED=$((FAILED+1)); echo "FAIL: $3 (no '$2' in '$1')" ;; esac; }

# Two real step images: the journey's register step, without and with pandas.
IMG="$OUT/register"; mkdir -p "$IMG/app"; : > "$IMG/app/__init__.py"
printf 'import mlflow.sklearn\n\n\ndef main():\n    raise SystemExit("main must never be called by the import check")\n\n\nif __name__ == "__main__":\n    main()\n' > "$IMG/app/entry.py"
printf 'FROM python:3.11-slim\nWORKDIR /app\nARG EXTRA=""\nRUN pip install --no-cache-dir "mlflow-skinny==2.19.0" "scikit-learn==1.5.2" ${EXTRA}\nCOPY app/ ./app/\nENTRYPOINT ["python", "-m", "app.entry"]\n' > "$IMG/Dockerfile"
docker build -q -t f76-register:broken "$IMG" >/dev/null && docker build -q -t f76-register:fixed --build-arg EXTRA="pandas==2.2.3" "$IMG" >/dev/null || { echo "FAIL: docker build"; exit 1; }

kind get clusters 2>/dev/null | grep -qx importcheck || kind create cluster --name importcheck --kubeconfig "$KUBECONFIG" --wait 120s \
  || { echo "FAIL: kind create cluster"; exit 1; }
kind load docker-image --name importcheck f76-register:broken f76-register:fixed >/dev/null || { echo "FAIL: kind load"; exit 1; }
kubectl label node --all --overwrite platform.kubecore.io/nodegroup-type=ci platform.kubecore.io/project=p >/dev/null
$K get deploy workflow-controller >/dev/null 2>&1 || {
  kubectl create ns argo
  kubectl apply -n argo --server-side -f "https://github.com/argoproj/argo-workflows/releases/download/v4.0.6/install.yaml" >/dev/null
  $K patch deploy workflow-controller --type=json -p='[{"op":"replace","path":"/spec/template/spec/containers/0/args","value":["--executor-image","quay.io/argoproj/argoexec:v4.0.6"]}]'
  $K rollout status deploy/workflow-controller --timeout=240s; }
# hera-render-exec: the executor's account of the check pod (workflowtaskresults only, as in the pools).
$K create sa hera-render-exec >/dev/null 2>&1
# Argo mounts the executor's token from the Secret <sa>.service-account-token when the pod automounts none.
printf 'apiVersion: v1\nkind: Secret\nmetadata:\n  name: hera-render-exec.service-account-token\n  annotations: {kubernetes.io/service-account.name: hera-render-exec}\ntype: kubernetes.io/service-account-token\n' \
  | $K apply -f - >/dev/null
$K delete wf --all >/dev/null 2>&1
$K create role wtr --verb=create,patch --resource=workflowtaskresults.argoproj.io >/dev/null 2>&1
$K create rolebinding wtr --role=wtr --serviceaccount=argo:default --serviceaccount=argo:hera-render-exec >/dev/null 2>&1

# The rendered templates, with build-push replaced by a stub that outputs the image it was told to "push".
helm template t "$CHART" --set github.org=acme --show-only templates/clusterworkflowtemplate-ml.yaml > "$OUT/ml.yaml"
yq '[.spec.templates[] | select(.name == "build-and-check" or .name == "import-check")]' "$OUT/ml.yaml" > "$OUT/templates.yaml"
cat > "$OUT/wf.yaml" <<WF
apiVersion: argoproj.io/v1alpha1
kind: Workflow
metadata:
  generateName: import-check-
spec:
  entrypoint: main
  serviceAccountName: default
  arguments:
    parameters:
    - {name: node_class, value: ci}
    - {name: project_name, value: p}
    - {name: app_name, value: wine}
    - {name: image, value: ""}
  templates:
  - name: main
    steps:
    - - name: build-push
        template: build-and-check
        arguments:
          parameters:
          - {name: step_name, value: register}
          - {name: step_path, value: steps/register}
          - {name: image_tag, value: dev-v1}
          - {name: new_version, value: "1"}
  - name: build-push
    inputs:
      parameters: [{name: step_name}, {name: step_path}, {name: image_tag}, {name: new_version}, {name: kaos_lib_package}, {name: engine_image}, {name: engine_version}, {name: engine_profile}]
    outputs:
      parameters:
      - name: check_image
        valueFrom: {path: /tmp/check-image, default: ""}
    container:
      image: alpine:3.20.10
      command: [sh, -c]
      args: ['printf "%s" "{{workflow.parameters.image}}" > /tmp/check-image']
WF
yq -i '.spec.templates += load("'"$OUT/templates.yaml"'")' "$OUT/wf.yaml"
docker pull -q alpine:3.20.10 >/dev/null && kind load docker-image --name importcheck alpine:3.20.10 >/dev/null

submit() { # submit IMAGE: prints the workflow name once it ended
  yq '.spec.arguments.parameters[3].value = "'"$1"'"' "$OUT/wf.yaml" > "$OUT/wf-run.yaml"
  NAME=$($K create -f "$OUT/wf-run.yaml" -o jsonpath='{.metadata.name}')
  for _ in $(seq 1 120); do
    P=$($K get wf "$NAME" -o jsonpath='{.status.phase}'); case "$P" in Succeeded|Failed|Error) break ;; esac; sleep 3; done
  $K get wf "$NAME" -o json > "$OUT/$NAME.json"; echo "$NAME"
}
# node WF NAME FIELD: the node of that name; for a retried step its last pod (`import-check(N)`), which carries the message.
node() { jq -r --arg n "$2" '[.status.nodes[] | select(.displayName == $n or (.type == "Pod" and (.displayName | startswith($n + "("))))]
  | sort_by(.type == "Pod") | last | .'"$3" "$OUT/$1.json"; }

W=$(submit f76-register:broken)
ok "$(jq -r .status.phase "$OUT/$W.json")" Failed "broken image: the build item fails"
MSG=$(node "$W" import-check message)
echo "  import-check message: $MSG"
has "$MSG" "Step register cannot start" "broken image: the message names the step"
has "$MSG" "importing app.entry failed: No module named 'pandas'" "... the module and the error"
has "$MSG" "Add pandas to the dependencies of steps/register" "... and what to add"
$K logs -l workflows.argoproj.io/workflow="$W" -c main --tail=5 > "$OUT/$W.log" 2>&1

W=$(submit f76-register:fixed)
ok "$(jq -r .status.phase "$OUT/$W.json")" Succeeded "fixed image: the build item succeeds"
POD=$($K get pods -l workflows.argoproj.io/workflow="$W" -o name | grep -- '-import-check-' | head -1)
LOG=$($K logs "$POD" -c main 2>&1); echo "  import-check log: $LOG"
has "$LOG" "app.entry imports, entry main found" "fixed image: the check imported the module and found main"
case "$LOG" in *"must never be called"*) FAILED=$((FAILED+1)); echo "FAIL: main was called" ;; *) PASSED=$((PASSED+1)); echo "PASS: main was never called" ;; esac

W=$(submit "")
ok "$(jq -r .status.phase "$OUT/$W.json")" Succeeded "no image to check: the item succeeds"
ok "$(jq -r '.status.nodes[] | select(.displayName == "import-check") | .phase' "$OUT/$W.json")" Skipped "no image to check: import-check is skipped"

# Time per check (evidence for the build-time cost): the import-check pod's node, start to end, and what the kubelet
# said about the image (here it was loaded into kind beforehand, so this is the check without the pull).
for f in "$OUT"/import-check-*.json; do
  jq -r '.status.nodes[] | select(.type == "Pod" and (.displayName | startswith("import-check("))) | "  timing: \(.displayName) \(.phase) \(((.finishedAt | fromdate) - (.startedAt | fromdate)))s"' "$f"
done
echo "passed: ${PASSED}, failed: ${FAILED} (evidence in ${OUT}; delete the cluster with: kind delete cluster --name importcheck)"
exit "$FAILED"
