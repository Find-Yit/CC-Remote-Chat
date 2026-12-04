#!/bin/bash
# 假 squeue：FAKE_SQUEUE_ALIVE 里列出的作业号算在运行，其余报 Invalid job id（已结束）。
j=""; while [ $# -gt 0 ]; do [ "$1" = -j ] && j=$2; shift; done
case " ${FAKE_SQUEUE_ALIVE:-} " in *" $j "*) echo RUNNING; exit 0;; esac
echo "slurm_load_jobs error: Invalid job id specified" >&2; exit 1
