#!/bin/sh
# Convert a Whisper model to CTranslate2 with int8 weights, into the clip worker's models volume.
#
#   clip-worker/scripts/convert-model.sh medium.en [volume]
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
OUT="/models/converted/${MODEL}-int8"

docker run --rm -v "${VOLUME}:/models" -e HF_HOME=/tmp/hf python:3.12-slim sh -ec "
  pip install --quiet --root-user-action=ignore \
    --extra-index-url https://download.pytorch.org/whl/cpu \
    ctranslate2==${CT2_VERSION} 'transformers[torch]'
  ct2-transformers-converter --model openai/whisper-${MODEL} --output_dir ${OUT}.tmp \
    --copy_files tokenizer.json preprocessor_config.json --quantization int8 --force
  rm -rf ${OUT} && mv ${OUT}.tmp ${OUT}
  chown -R 1000:1000 /models/converted
  ls -l ${OUT}
"
