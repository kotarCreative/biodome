# syntax=docker/dockerfile:1
# Minimal Blood 0.0.19 build environment for the native Biodome CLI.
# Network is needed only while building this image (Ubuntu apt repositories).
FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      binutils \
      clang-18 \
      libc6-dev \
 && rm -rf /var/lib/apt/lists/*

# Expose clang-18 under the conventional compiler driver names.
RUN ln -sf /usr/bin/clang-18 /usr/local/bin/clang \
 && ln -sf /usr/bin/clang-18 /usr/local/bin/cc

ENV BLOOD_CC=/usr/bin/clang-18
WORKDIR /work
