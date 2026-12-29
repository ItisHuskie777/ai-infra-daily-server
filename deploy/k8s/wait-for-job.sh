#!/bin/sh
# Waits until a Job has ended, prints what its containers wrote, and fails if it failed:
#
#   deploy/k8s/wait-for-job.sh aid-check
#
# `kubectl wait` waits for one condition, so with `complete` it does not see a failure and
# goes on until its time is up. The Job has a time limit of its own, and fails after it.
set -eu

job=${1:?the name of the job}

ask() {
    kubectl --namespace ai-infra-daily get "job/$job" --output "jsonpath=$1"
}

while true; do
    # An assignment that fails ends the script: no such job, or no cluster.
    ended=$(ask '{.status.conditions[?(@.status=="True")].type}')

    case " $ended " in
        *" Complete "* | *" Failed "*) break ;;
    esac

    sleep "${POLL_SECONDS:-5}"
done

# A pod that was stopped because its time was up is gone, and its logs with it.
kubectl --namespace ai-infra-daily logs "job/$job" --all-containers --prefix --tail=-1 || true

case " $ended " in
    *" Failed "*)
        echo "$job FAILED: $(ask '{.status.conditions[?(@.type=="Failed")].message}')" >&2
        exit 1
        ;;
esac

echo "$job ended well"
