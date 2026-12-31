#!/bin/bash

USERNAME=$(python /app/get_username.py)
source /maap-dps.env
export MAAP_API_HOST
export DPS_MACHINE_TOKEN
export DEFAULT_OUTPUT_BUCKET
# Fail before any compute if the output location cannot be resolved/published to
python /app/validate_output_target.py || exit $?
MAAP_PGT=$(python /app/get_maap_pgt_token.py) || exit $?
export MAAP_PGT
unset DPS_MACHINE_TOKEN

mkdir -p input
set -ex
CWL_FILE=$1
aws s3 cp "$CWL_FILE" .
CWL_FILE=$(basename "$CWL_FILE")
# Create inputs.yml from hysds context for input to cwltool command
python /app/create_inputs.py $CWL_FILE
CWLTOOL_TMP_DIR="$PWD/cwltool_tmp"
mkdir -p $CWLTOOL_TMP_DIR

# Record container resource use in container_docker_stats.json, which HySDS adds to the job metrics.
# It runs until the script exits. It never changes the job's exit code, and is killed
# if it hasn't stopped within about 5 seconds.
python /app/container_stats.py "$PWD" &
STATS_PID=$!
stop_container_stats() {
    local exit_code=$?
    set +ex
    kill -TERM "$STATS_PID" 2>/dev/null
    for _ in {1..50}; do
        kill -0 "$STATS_PID" 2>/dev/null || break
        sleep 0.1
    done
    kill -KILL "$STATS_PID" 2>/dev/null
    wait "$STATS_PID" 2>/dev/null
    exit "$exit_code"
}
trap stop_container_stats EXIT

cwltool --quiet --disable-color --no-read-only --timestamps --leave-tmpdir \
        --preserve-environment MAAP_PGT --preserve-environment MAAP_API_HOST \
        --cidfile-dir $PWD --tmpdir-prefix $CWLTOOL_TMP_DIR --log-dir ${PWD} \
        --write-summary ${PWD}/cwl_summary.json \
        ${CWL_FILE} inputs.yml || (tail -n 20 _stderr.txt > _alt_traceback.txt && exit 1)

# Stage out: discover all CWL outputs with metadata
echo "=== Starting Stage Out Process ==="
python /app/stage_out.py ${CWL_FILE} --json-output --cwl-summary ${PWD}/cwl_summary.json > /tmp/stage_out_result.json

# Process outputs using Python to handle multiple outputs
python /app/process_outputs.py /tmp/stage_out_result.json --cwl-summary ${PWD}/cwl_summary.json

