# shellcheck shell=bash
# Shared by the root-owned QA read-only wrappers (OFF-1698): qa-run, qa-canary,
# qa-names and qa-digest in /usr/local/sbin. Sourced by them, never executed.
# Installed root:root 0644 by the qa-runner role; nothing here is writable by qa.
#
# Secret handling: the bootstrap client secret and the Infisical access token
# reach the infisical CLI only as environment variables, and /qa values move
# only through pipes and bash builtins, so no secret is ever on a command line
# (any user can read argv through ps or /proc/<pid>/cmdline) or printed.

# Start over from an empty environment: bash -p ignores imported functions
# (BASH_FUNC_*) but still hands them, and anything else it did not import, to
# every child. The initial environment of this process is fixed at exec, so an
# empty /proc/$$/environ cannot be faked by the caller; no secret exists yet.
# (A /proc file reports size 0, so test for a first entry, not with -s.)
# The read itself decides: 0 is a first entry (re-exec); 1 with nothing read
# is an empty environment; 1 with data read (an entry with no NUL) and an
# environ that cannot be opened (QA__rc stays 2) fail closed, because neither
# proves the environment is empty. Bash's read also returns 1 for a read(2)
# error with nothing read, which it cannot tell from EOF; the exported-variable
# clear below still runs in that case.
QA__rc=2 QA__name=
{ IFS= read -r -d '' QA__name; QA__rc=$?; } 2>/dev/null < "/proc/$$/environ"
case "$QA__rc" in
  0)
    exec /usr/bin/env -i /bin/bash -p -- "$0" "$@"
    exit 1
    ;;
  1)
    if [ -n "$QA__name" ]; then
      printf '%s: cannot read /proc/%s/environ\n' "${0##*/}" "$$" >&2
      exit 1
    fi
    ;;
  *)
    printf '%s: cannot read /proc/%s/environ\n' "${0##*/}" "$$" >&2
    exit 1
    ;;
esac
unset -v QA__rc

# Drop every inherited variable first, before this file assigns anything: a
# variable the caller exported keeps its export flag when reassigned, so
# clearing after the assignments below would wipe them instead. No local name
# is used, so nothing the caller exported (IFS included) survives in a shadow.
while IFS= read -r QA__name; do
  unset -v "$QA__name" 2>/dev/null # readonly ones (SHELLOPTS) stay, -p ignores them
done < <(compgen -e)
unset -v QA__name

QA_ENV_FILE=/etc/officina-qa/infisical.env
QA_INFISICAL=/usr/bin/infisical
QA_SETPRIV=/usr/bin/setpriv
QA_CANARY=/opt/qa/canary.sh
QA_JQ=/usr/bin/jq
QA_USER=qa
QA_HOME=/home/qa
QA_PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright

# The documented /qa read-only key set: the only secrets a probe receives.
QA_KEYS=(QA_TEST_CUSTOMER_EMAIL QA_TEST_CUSTOMER_PASSWORD QA_OPERATOR_CF_ACCESS_CLIENT_ID QA_OPERATOR_CF_ACCESS_CLIENT_SECRET QA_MARKETING_CF_ACCESS_CLIENT_ID QA_MARKETING_CF_ACCESS_CLIENT_SECRET QA_PADDLE_SANDBOX_API_KEY QA_GH_TOKEN QA_LINEAR_API_KEY QA_GRAFANA_SA_TOKEN QA_GRAFANA_URL)

qa_die() {
  printf '%s: %s\n' "${0##*/}" "$1" >&2
  exit 1
}

# Start from a fixed environment and directory (the inherited environment is
# already gone, see above), so nothing the caller sets can steer a wrapper.
qa_clean_env() {
  # /usr/local/bin holds role-installed tools (linear); every PATH directory is root-owned.
  export PATH=/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/root LANG=C.UTF-8
  umask 077
  cd / || qa_die "cannot change to /"
}

qa_is_listed_key() {
  local k
  for k in "${QA_KEYS[@]}"; do
    [ "$k" = "$1" ] && return 0
  done
  return 1
}

# Read the bootstrap credential file as data (never sourced) into shell-local
# variables, then log in. Sets QA_TOKEN (not exported). With the argument keep,
# also sets QA_BOOTSTRAP_ID and QA_BOOTSTRAP_SECRET (not exported), for a
# caller that checks its output for them. Accepts only the subset
# of shell assignment syntax that reads the same here as under the canary's
# sourcing, as an allowlist:
#   - blank lines, comment lines, leading spaces and tabs, an `export ` prefix;
#   - a NAME that is a shell identifier;
#   - a single-quoted value (anything but a single quote), a double-quoted value
#     with no backslash, dollar or backtick, or an unquoted value made only of
#     the literal characters A-Z a-z 0-9 . _ / : @ % + , = - (so no `~`);
#   - after the value, nothing, or spaces/tabs and then optionally a `#` comment.
# Anything else, a carriage return anywhere included, is refused with the line
# number, never the line, so no secret is printed.
qa_login() {
  local line key value quote rest n=0 host="" cid="" csec=""
  [ -r "$QA_ENV_FILE" ] || qa_die "cannot read the QA credential file"
  QA_PROJECT="" QA_ENVIRONMENT="" QA_FOLDER=""
  while IFS= read -r line || [ -n "$line" ]; do
    n=$((n + 1))
    case "$line" in *$'\r'*) qa_die "unsupported syntax in the QA credential file (line $n: carriage return)" ;; esac
    line=${line#"${line%%[![:blank:]]*}"}
    case "$line" in '' | '#'*) continue ;; esac
    case "$line" in
      export[[:blank:]]*)
        line=${line#export}
        line=${line#"${line%%[![:blank:]]*}"}
        ;;
    esac
    case "$line" in *=*) ;; *) qa_die "unsupported syntax in the QA credential file (line $n: not an assignment)" ;; esac
    key=${line%%=*}
    case "$key" in '' | [0-9]* | *[!A-Za-z0-9_]*) qa_die "unsupported syntax in the QA credential file (line $n: invalid name)" ;; esac
    value=${line#*=}
    case "$value" in
      \"* | \'*)
        quote=${value:0:1}
        value=${value:1}
        case "$value" in *"$quote"*) ;; *) qa_die "unsupported syntax in the QA credential file (line $n: unclosed quote)" ;; esac
        rest=${value#*"$quote"}
        value=${value%%"$quote"*}
        if [ "$quote" = '"' ]; then
          case "$value" in *[\\\$\`]*) qa_die "unsupported syntax in the QA credential file (line $n: escape or expansion)" ;; esac
        fi
        ;;
      *)
        rest=${value#"${value%%[[:blank:]]*}"}
        value=${value%%[[:blank:]]*}
        case "$value" in
          *[!A-Za-z0-9._/:@%+,=-]*) qa_die "unsupported syntax in the QA credential file (line $n: unquoted value outside the literal set)" ;;
        esac
        ;;
    esac
    # Only spaces/tabs, then optionally a comment; a `#` must follow a blank.
    case "$rest" in
      '') ;;
      [[:blank:]]*)
        rest=${rest#"${rest%%[![:blank:]]*}"}
        case "$rest" in '' | '#'*) ;; *) qa_die "unsupported syntax in the QA credential file (line $n: text after the value)" ;; esac
        ;;
      *) qa_die "unsupported syntax in the QA credential file (line $n: text after the value)" ;;
    esac
    case "$key" in
      QA_INFISICAL_HOST) host=$value ;;
      QA_INFISICAL_PROJECT_ID) QA_PROJECT=$value ;;
      QA_INFISICAL_ENV) QA_ENVIRONMENT=$value ;;
      QA_INFISICAL_PATH) QA_FOLDER=$value ;;
      QA_INFISICAL_CLIENT_ID) cid=$value ;;
      QA_INFISICAL_CLIENT_SECRET) csec=$value ;;
    esac
  done < "$QA_ENV_FILE"
  line="" value=""
  [ -n "$host" ] && [ -n "$QA_PROJECT" ] && [ -n "$QA_ENVIRONMENT" ] && [ -n "$QA_FOLDER" ] \
    && [ -n "$cid" ] && [ -n "$csec" ] || qa_die "the QA credential file is incomplete"
  QA_DOMAIN="$host/api"
  QA_TOKEN=$(INFISICAL_UNIVERSAL_AUTH_CLIENT_ID="$cid" INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET="$csec" \
    "$QA_INFISICAL" login --method=universal-auth --domain="$QA_DOMAIN" --plain --silent 2>/dev/null)
  local rc=$?
  [ "${1-}" != keep ] || QA_BOOTSTRAP_ID=$cid QA_BOOTSTRAP_SECRET=$csec
  csec=""
  [ "$rc" -eq 0 ] && [ -n "$QA_TOKEN" ] || qa_die "Infisical login failed"
}

# Fetch /qa as JSON ([{secretKey, secretValue}, ...]) into QA_JSON (not exported).
qa_fetch() {
  qa_login
  QA_JSON=$(INFISICAL_TOKEN="$QA_TOKEN" "$QA_INFISICAL" secrets --projectId="$QA_PROJECT" \
    --env="$QA_ENVIRONMENT" --path="$QA_FOLDER" --domain="$QA_DOMAIN" --silent --output json 2>/dev/null) \
    || qa_die "reading the QA secrets failed"
  QA_TOKEN=""
  # Validate the whole response once, so no later reader can stop partway or read a null as a value.
  # Slurped: exactly one JSON document, an array whose keys are non-empty, unique and NUL-free
  # strings and whose values are NUL-free strings, so every wrapper sees the same value for a key.
  printf '%s' "$QA_JSON" | "$QA_JQ" -se 'length == 1 and (.[0] | type == "array" and all(.[]; type == "object"
      and (.secretKey | type) == "string" and (.secretValue | type) == "string"
      and (.secretKey | length > 0)
      and (.secretKey | contains("\u0000") | not) and (.secretValue | contains("\u0000") | not))
      and ((map(.secretKey) | unique | length) == length))' \
    >/dev/null 2>&1 || qa_die "unexpected Infisical response"
}

# Print the /qa key names, sorted, one per line.
qa_names() {
  printf '%s' "$QA_JSON" | "$QA_JQ" -r '.[].secretKey' | LC_ALL=C sort
}

# Export each listed key present in QA_JSON, and nothing else from it; then
# clear QA_JSON. Fails when no listed key is present.
qa_export_listed() {
  local key value exported=0
  while IFS= read -r -d '' key; do
    IFS= read -r -d '' value || qa_die "unexpected Infisical response"
    qa_is_listed_key "$key" || continue
    export "$key=$value"
    exported=$((exported + 1))
  done < <(printf '%s' "$QA_JSON" | "$QA_JQ" -j '.[] | .secretKey, "\u0000", .secretValue, "\u0000"')
  wait "$!" || qa_die "unexpected Infisical response"
  QA_JSON="" value=""
  [ "$exported" -gt 0 ] || qa_die "no listed QA key was found"
}

# qa_exec_as_qa <dir> <command> [args]: drop to qa (no new privileges, no
# capabilities) and run the command in <dir> with qa's identity variables.
# Root never changes into <dir>: bash, already running as qa, does, so a path
# qa swapped for a symlink gains it nothing. The command is exec'd by name, so
# an argument containing "=" is never read as an assignment.
qa_exec_as_qa() {
  local dir=$1
  shift
  export HOME="$QA_HOME" USER="$QA_USER" LOGNAME="$QA_USER" SHELL=/bin/bash \
    PATH=/usr/local/bin:/usr/bin:/bin PLAYWRIGHT_BROWSERS_PATH="$QA_PLAYWRIGHT_BROWSERS_PATH"
  umask 022
  # shellcheck disable=SC2016 # expanded by the inner bash, as qa
  exec "$QA_SETPRIV" --reuid="$QA_USER" --regid="$QA_USER" --init-groups --no-new-privs \
    --inh-caps=-all --bounding-set=-all -- /bin/bash --noprofile --norc -c 'cd -- "$1" || exit 1; shift; exec -- "$@"' \
    qa-exec "$dir" "$@"
}
