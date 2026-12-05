#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname -- "$0")/../../.."
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

git clone --quiet --shared --no-checkout -- "$PWD" "$work/checkout"
git -C "$work/checkout" checkout --quiet --detach HEAD
cp -- pkg/continuity/package.sh "$work/checkout/pkg/continuity/package.sh"
cd "$work/checkout"
git add -- pkg/continuity/package.sh
if ! git diff --cached --quiet; then
  git -c user.name='Package test' -c user.email='package-test@example.test' \
    commit --quiet -m 'Test the packaging script from this worktree'
fi

export PATH="$work:$PATH"
export PACKAGE_LOG="$work/docker.log"
export PACKAGE_CHECKOUT="$work/checkout"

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
if grep -Eq '(^kind: Job$|localhost/hyops-continuity-worker:dev|imagePullPolicy: Never)' "$work/bundle/install.yaml"; then
  echo 'ERR: install contains an executor Job or local-only image settings' >&2
  exit 1
fi

grep -Fq "\"revision\": \"$revision\"" "$work/bundle/images.json"
grep -Fq "\"worker\": \"$worker\"" "$work/bundle/images.json"
grep -Fq "\"postgresql_executor\": \"$executor\"" "$work/bundle/images.json"

expect_failure "${package[@]}" "$repository" "$work/bundle"
grep -Fq 'output directory must be new' "$work/failure.log"
