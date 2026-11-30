# shellcheck shell=bash
# Shared by the root-owned QA read-only wrappers (OFF-1698): qa-run, qa-canary,
# qa-names and qa-digest in /usr/local/sbin. Sourced by them, never executed.
# Installed root:root 0644 by the qa-runner role; nothing here is writable by qa.
#
# Secret handling: the bootstrap client secret and the Infisical access token
# reach the infisical CLI only as environment variables, and /qa values move
# only through pipes and bash builtins, so no secret is ever on a command line
# (any user can read argv through ps or /proc/<pid>/cmdline) or printed.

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

# Drop every inherited variable and start from a fixed environment, so nothing
# the caller sets (sudo resets the environment anyway) can steer a wrapper.
qa_clean_env() {
  local IFS=$'\n' v
  for v in $(compgen -e); do
    unset "$v"
  done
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
# variables, then log in. Sets QA_TOKEN (not exported).
qa_login() {
  local line key value host="" cid="" csec=""
  [ -r "$QA_ENV_FILE" ] || qa_die "cannot read the QA credential file"
  QA_PROJECT="" QA_ENVIRONMENT="" QA_FOLDER=""
  while IFS= read -r line || [ -n "$line" ]; do
    key=${line%%=*}
    value=${line#*=}
    case "$key" in
      QA_INFISICAL_HOST) host=$value ;;
      QA_INFISICAL_PROJECT_ID) QA_PROJECT=$value ;;
      QA_INFISICAL_ENV) QA_ENVIRONMENT=$value ;;
      QA_INFISICAL_PATH) QA_FOLDER=$value ;;
      QA_INFISICAL_CLIENT_ID) cid=$value ;;
      QA_INFISICAL_CLIENT_SECRET) csec=$value ;;
    esac
  done < "$QA_ENV_FILE"
  [ -n "$host" ] && [ -n "$QA_PROJECT" ] && [ -n "$QA_ENVIRONMENT" ] && [ -n "$QA_FOLDER" ] \
    && [ -n "$cid" ] && [ -n "$csec" ] || qa_die "the QA credential file is incomplete"
  QA_DOMAIN="$host/api"
  QA_TOKEN=$(INFISICAL_UNIVERSAL_AUTH_CLIENT_ID="$cid" INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET="$csec" \
    "$QA_INFISICAL" login --method=universal-auth --domain="$QA_DOMAIN" --plain --silent 2>/dev/null)
  local rc=$?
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
  # Keys must be non-empty and unique, so every wrapper sees the same value for a key.
  printf '%s' "$QA_JSON" | "$QA_JQ" -e 'type == "array" and all(.[]; type == "object"
      and (.secretKey | type) == "string" and (.secretValue | type) == "string"
      and (.secretKey | length > 0)
      and (.secretKey | contains("\u0000") | not) and (.secretValue | contains("\u0000") | not))
      and ((map(.secretKey) | unique | length) == length)' \
    >/dev/null 2>&1 || qa_die "unexpected Infisical response"
}

# Print the /qa key names, sorted, one per line.
qa_names() {
  printf '%s' "$QA_JSON" | "$QA_JQ" -r '.[].secretKey' | LC_ALL=C sort
}
