#!/bin/sh
# Convert a Whisper model to CTranslate2 with int8 weights, into the clip worker's models volume.
#
#   clip-worker/scripts/convert-model.sh medium.en [volume]
#   clip-worker/scripts/convert-model.sh distil-large-v3 [volume]
#
# Model names are faster-whisper's: `medium.en`, `large-v3`, ... come from openai/whisper-<name>,
# `distil-*` (distil-large-v3, distil-medium.en, ...) from distil-whisper/<name>. A full Hugging
# Face repo id (`owner/name`) is used as is, and lands in converted/<name>-int8.
#
# The volume defaults to the compose project's (`<project>_whisper-models`); pass yours if it's
# named differently. The model lands in /models/converted/<model>-int8; point
# WHISPER_MODEL_PATH at that directory and keep WHISPER_MODEL as it is (see README, Memory).
#
# Runs in a throwaway container because the converter needs transformers and torch, which the
# worker image doesn't have. Keep CT2_VERSION in step with ctranslate2 in uv.lock.
set -eu

MODEL="${1:?usage: $0 <model, e.g. medium.en> [volume]}"
VOLUME="${2:-$(basename "$(cd "$(dirname "$0")/../.." && pwd)")_whisper-models}"
CT2_VERSION="${CT2_VERSION:-4.8.3}"
case "$MODEL" in
  */*) REPO="$MODEL" ;;
  distil-*) REPO="distil-whisper/$MODEL" ;;
  *) REPO="openai/whisper-$MODEL" ;;
esac
OUT="/models/converted/${MODEL##*/}-int8"

docker run --rm -v "${VOLUME}:/models" -e HF_HOME=/tmp/hf python:3.12-slim sh -ec "
  pip install --quiet --root-user-action=ignore \
    --extra-index-url https://download.pytorch.org/whl/cpu \
    ctranslate2==${CT2_VERSION} 'transformers[torch]'
  ct2-transformers-converter --model ${REPO} --output_dir ${OUT}.tmp \
    --copy_files tokenizer.json preprocessor_config.json --quantization int8 --force
  rm -rf ${OUT} && mv ${OUT}.tmp ${OUT}
  chown -R 1000:1000 /models/converted
  ls -l ${OUT}
"
