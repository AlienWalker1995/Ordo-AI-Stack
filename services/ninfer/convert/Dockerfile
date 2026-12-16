# The NInfer weight converter (tools.convert) at the engine commit services/ninfer/Dockerfile pins,
# for converting source checkpoints into .ninfer artifacts on the CPU or on the GPU (upstream's
# default). Built and run by services/ninfer/convert/run.sh; see services/ninfer/README.md
# "Converting weights". Upstream's converter needs Python 3.11 with PyTorch and NumPy, and CUDA
# conversion compiles its encoders on first use with a CUDA toolkit, a C++ compiler and Ninja
# (docs/weight-conversion.md). Its grouped-integer and stored-scale encoders give the same codes on
# CPU and CUDA (exact FP64 error, deterministic ties), so the device changes the time, not the file.

# nvidia/cuda:13.0.2-devel-ubuntu24.04, the toolkit services/ninfer builds with
FROM nvidia/cuda:13.0.2-devel-ubuntu24.04@sha256:5dc1bca23d05bd37b011be68ec470c03b403a5da07ec3a86e41af9470e9d0cc6 AS cuda

# python:3.11-slim
FROM python:3.11-slim@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates curl git g++ \
    && rm -rf /var/lib/apt/lists/*

# The toolkit for the converter's JIT-compiled CUDA encoders (torch.utils.cpp_extension), built for
# the RTX 5090 only.
COPY --from=cuda /usr/local/cuda-13.0 /usr/local/cuda-13.0
ENV CUDA_HOME=/usr/local/cuda-13.0 \
    PATH=/usr/local/cuda-13.0/bin:${PATH} \
    TORCH_CUDA_ARCH_LIST=12.0

# Every package pinned to an exact version in requirements.txt.
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cu130 \
        --extra-index-url https://pypi.org/simple -r /tmp/requirements.txt

# Must equal NINFER_COMMIT in services/ninfer/Dockerfile: an artifact is converted by the same
# engine revision that serves it. The build checks the fetched commit is exactly this sha.
ARG NINFER_COMMIT=10fed7e83b7c219f5c94af41de441cf2ad24c608
WORKDIR /ninfer
RUN git init -q \
    && git remote add origin https://github.com/Neroued/ninfer \
    && git fetch -q --depth 1 origin "${NINFER_COMMIT}" \
    && git checkout -q FETCH_HEAD \
    && test "$(git rev-parse HEAD)" = "${NINFER_COMMIT}"

COPY convert.sh fetch.sh patch_tensors.py /usr/local/bin/
COPY inputs /inputs
ENTRYPOINT ["/bin/sh", "/usr/local/bin/convert.sh"]
