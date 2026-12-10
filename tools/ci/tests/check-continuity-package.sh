#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname -- "$0")/../../.."
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

git clone --quiet --shared --no-checkout -- "$PWD" "$work/checkout"
git -C "$work/checkout" checkout --quiet --detach HEAD
cp -- pkg/continuity/{package.sh,tag-release-images.sh,publish-chart.sh,README.md,CONTRIBUTING.md} "$work/checkout/pkg/continuity/"
cd "$work/checkout"
git add -- pkg/continuity/{package.sh,tag-release-images.sh,publish-chart.sh,README.md,CONTRIBUTING.md}
if ! git diff --cached --quiet; then
  git -c user.name='Package test' -c user.email='package-test@example.test' \
    commit --quiet -m 'Test the packaging script from this worktree'
fi

export PATH="$work:$PATH"
export PACKAGE_LOG="$work/docker.log"
export PACKAGE_CHECKOUT="$work/checkout"
export PACKAGE_TAGS="$work/tags"
mkdir -p "$PACKAGE_TAGS"

cat > "$work/docker" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> "$PACKAGE_LOG"
case "$1" in
  build)
    if [[ ${PACKAGE_EDIT_SOURCE:-} == 1 && "$*" == *continuity-worker/Dockerfile* ]]; then
      cat > /dev/null
      printf '\n# Uncommitted packaging test edit\n' >> "$PACKAGE_CHECKOUT/hyops/controller/execution.py"
    elif [[ ${PACKAGE_EDIT_SOURCE:-} == 1 && "$*" == *retirement-executor/Dockerfile* ]]; then
      input=$(tar -xOf - hyops/controller/execution.py)
      if [[ "$input" == *'Uncommitted packaging test edit'* ]]; then
        echo 'ERR: build includes uncommitted checkout change' >&2
        exit 1
      fi
    else
      cat > /dev/null
    fi
    ;;
  image) printf '%s\n' 'linux/amd64' ;;
  buildx)
    [[ $2 == imagetools ]]
    case "$3" in
      inspect)
        ref=$6
        if [[ "$ref" == "${PACKAGE_INSPECT_DENIED:-}" ]]; then
          echo 'unauthorized: permission denied' >&2
          exit 1
        fi
        if [[ "$ref" == *@sha256:* ]]; then
          printf '%s\n' "${ref##*@}"
        elif [[ -f "$PACKAGE_TAGS/${ref##*/}" ]]; then
          cat "$PACKAGE_TAGS/${ref##*/}"
        else
          printf 'ERROR: %s: not found\n' "$ref" >&2
          exit 1
        fi
        ;;
      create)
        [[ $4 == --prefer-index=false && $5 == --tag ]]
        target=$6
        source=$7
        printf '%s\n' "${source##*@}" > "$PACKAGE_TAGS/${target##*/}"
        ;;
      *) exit 2 ;;
    esac
    ;;
  push)
    if [[ $# != 2 || ${PACKAGE_PUSH_ERROR:-} == "$2" ]]; then
      exit 1
    fi
    if [[ ${PACKAGE_NO_DIGEST:-} == "$2" ]]; then
      exit 0
    fi
    echo 'layer: Pushed'
    case "$2" in
      */continuity-worker:*) printf '%s: digest: sha256:%064d size: 1\n' "${2##*:}" 1 ;;
      */retirement-executor:*)
        if [[ -n ${PACKAGE_OUTPUT_RACE:-} ]]; then
          mkdir -- "$PACKAGE_OUTPUT_RACE"
          printf '%s\n' preserved > "$PACKAGE_OUTPUT_RACE/sentinel"
        fi
        printf '%s: digest: sha256:%064d size: 1\n' "${2##*:}" 2
        ;;
      *) exit 2 ;;
    esac
    ;;
  *) exit 2 ;;
esac
EOF
chmod +x "$work/docker"

repository=registry.example.test/hyops
package=(bash pkg/continuity/package.sh)
expect_failure() {
  if "$@" > "$work/failure.log" 2>&1; then
    printf 'ERR: expected packaging to fail: %s\n' "$*" >&2
    return 1
  fi
}

expect_failure "${package[@]}" hyops "$work/invalid"
grep -Fq 'explicit registry' "$work/failure.log"
printf '\n# Dirty checkout fixture\n' >> config/kustomization.yaml
expect_failure "${package[@]}" "$repository" "$work/dirty"
grep -Fq 'clean checkout' "$work/failure.log"
git restore -- config/kustomization.yaml
test ! -e "$PACKAGE_LOG"
test ! -e "$work/invalid"
test ! -e "$work/dirty"

revision=$(git rev-parse HEAD)
PACKAGE_PUSH_ERROR="$repository/retirement-executor:git-$revision" \
  expect_failure "${package[@]}" "$repository" "$work/failed-push"
test ! -e "$work/failed-push"

PACKAGE_NO_DIGEST="$repository/continuity-worker:git-$revision" \
  expect_failure "${package[@]}" "$repository" "$work/missing-digest"
grep -Fq 'no unique registry digest' "$work/failure.log"
test ! -e "$work/missing-digest"

PACKAGE_OUTPUT_RACE="$work/occupied" expect_failure "${package[@]}" "$repository" "$work/occupied"
test "$(cat "$work/occupied/sentinel")" = preserved
test ! -e "$work/occupied/images.json"

PACKAGE_EDIT_SOURCE=1 "${package[@]}" "$repository" "$work/bundle"
grep -Fq 'Uncommitted packaging test edit' hyops/controller/execution.py
git restore -- hyops/controller/execution.py
worker=$(printf '%s/continuity-worker@sha256:%064d' "$repository" 1)
executor=$(printf '%s/retirement-executor@sha256:%064d' "$repository" 2)
grep -Fq "image: $worker" "$work/bundle/install.yaml"
grep -Fq 'imagePullPolicy: IfNotPresent' "$work/bundle/install.yaml"
grep -Fq 'kubernetes.io/os: linux' "$work/bundle/install.yaml"
grep -Fq 'kubernetes.io/arch: amd64' "$work/bundle/install.yaml"
if grep -Eq '(^kind: Job$|localhost/hyops-continuity-worker:dev|imagePullPolicy: Never)' "$work/bundle/install.yaml"; then
  echo 'ERR: install contains an executor Job or local-only image settings' >&2
  exit 1
fi

grep -Fq "\"revision\": \"$revision\"" "$work/bundle/images.json"
grep -Fq "\"worker\": \"$worker\"" "$work/bundle/images.json"
grep -Fq "\"postgresql_executor\": \"$executor\"" "$work/bundle/images.json"
source_url="https://github.com/hybridops-tech/hybridops-core/blob/$revision"
grep -Fq "[Containerlab]($source_url/adapters/containerlab/README.md)" "$work/bundle/README.md"
grep -Fq "[PostgreSQL]($source_url/pkg/retirement-executor/README.md)" "$work/bundle/README.md"
grep -Fq "[Build and test the bundle]($source_url/pkg/continuity/CONTRIBUTING.md)" "$work/bundle/README.md"
grep -Fq 'apply --server-side -f install.yaml' "$work/bundle/README.md"
if grep -Fq '](../' "$work/bundle/README.md"; then
  echo 'ERR: bundle guide contains unresolved repository links' >&2
  exit 1
fi

expect_failure "${package[@]}" "$repository" "$work/bundle"
grep -Fq 'output directory must be new' "$work/failure.log"

release_repository=ghcr.io/example/core
release_tag=v1.2.3
metadata="$work/release-images.json"
jq --arg from "$repository" --arg to "$release_repository" \
  '.worker |= sub($from; $to) | .postgresql_executor |= sub($from; $to)' \
  "$work/bundle/images.json" > "$metadata"
promote=(bash pkg/continuity/tag-release-images.sh "$release_repository" "$release_tag" "$metadata")
worker_tag="$PACKAGE_TAGS/continuity-worker:$release_tag"
executor_tag="$PACKAGE_TAGS/retirement-executor:$release_tag"

PACKAGE_INSPECT_DENIED="$release_repository/retirement-executor:$release_tag" \
  expect_failure "${promote[@]}"
grep -Fq 'cannot resolve' "$work/failure.log"
test ! -e "$worker_tag"

printf 'sha256:%064d\n' 3 > "$executor_tag"
expect_failure "${promote[@]}"
grep -Fq 'refusing to overwrite release image' "$work/failure.log"
test ! -e "$worker_tag"
test "$(cat "$executor_tag")" = "$(printf 'sha256:%064d' 3)"
rm -- "$executor_tag"

"${promote[@]}"
test "$(cat "$worker_tag")" = "${worker##*@}"
test "$(cat "$executor_tag")" = "${executor##*@}"
"${promote[@]}"
test "$(grep -c '^buildx imagetools create ' "$PACKAGE_LOG")" = 2

export TEST_CHART_STORE="$work/registry-chart"
cat > "$work/helm" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
case "$1" in
  show)
    printf 'name: %s\nversion: %s\nannotations:\n  org.opencontainers.image.revision: %s\n' \
      "${TEST_CHART_NAME:-hyops}" "${TEST_CHART_VERSION:-1.2.3}" \
      "${TEST_CHART_REVISION:-$(git rev-parse HEAD)}"
    ;;
  pull)
    if [[ ${TEST_CHART_DENIED:-} || ( "$*" == *--registry-config* && ${TEST_CHART_PRIVATE:-} ) ]]; then
      echo '403: denied' >&2
      exit 1
    fi
    if [[ ! -f "$TEST_CHART_STORE" ]]; then
      printf '%s:%s: not found\n' "$2" "$4" >&2
      exit 1
    fi
    cp -- "$TEST_CHART_STORE" "${@: -1}/hyops-$4.tgz"
    ;;
  push)
    test ! -e "$TEST_CHART_STORE"
    cp -- "$2" "$TEST_CHART_STORE"
    ;;
  *) exit 2 ;;
esac
EOF
chmod +x "$work/helm"

archive="$work/hyops-1.2.3.tgz"
printf '%s\n' 'verified chart' > "$archive"
publish=(bash pkg/continuity/publish-chart.sh "$archive" "oci://$release_repository" 1.2.3)

for field in NAME VERSION REVISION; do
  expect_failure env "TEST_CHART_$field=unexpected" "${publish[@]}"
  grep -Fq 'chart metadata does not match' "$work/failure.log"
  test ! -e "$TEST_CHART_STORE"
done

TEST_CHART_DENIED=1 expect_failure "${publish[@]}"
grep -Fq 'cannot resolve chart' "$work/failure.log"
test ! -e "$TEST_CHART_STORE"

TEST_CHART_PRIVATE=1 expect_failure "${publish[@]}"
grep -Fq 'make oci://' "$work/failure.log"
cmp -- "$archive" "$TEST_CHART_STORE"

"${publish[@]}"
printf '%s\n' 'changed chart' > "$archive"
expect_failure "${publish[@]}"
grep -Fq 'refusing to overwrite chart' "$work/failure.log"
test "$(cat "$TEST_CHART_STORE")" = 'verified chart'
