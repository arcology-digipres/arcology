#################
# Arcology Analysis Worker
#
# Multi-stage build that compiles analysis tools and includes the worker script.
#
# Build:
#   docker build -t arcology-worker -f worker/Dockerfile .
#
# Run single worker:
#   docker run -v /path/to/uploads:/data/uploads \
#              -v /path/to/outputs:/data/outputs \
#              -e ARCOLOGY_API=http://host.docker.internal:5000/api \
#              arcology-worker
#
# Run multiple workers (for parallel processing):
#   docker-compose up -d --scale worker=4
#
#################

# Shared OS setup: Ubuntu's docker-clean hook otherwise deletes the .deb files
# held by BuildKit cache mounts. Keep downloads in the mounts, not image layers.
FROM ubuntu:24.04 AS ubuntu-base
ARG DEBIAN_FRONTEND=noninteractive
RUN rm -f /etc/apt/apt.conf.d/docker-clean && \
    printf 'Binary::apt::APT::Keep-Downloaded-Packages "true";\nAPT::Keep-Downloaded-Packages "true";\n' \
        > /etc/apt/apt.conf.d/keep-cache
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get -y upgrade

# Keep tool source/build stages independent while sharing installed toolchains.
FROM ubuntu-base AS fetch-base
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends ca-certificates git openssh-client wget

FROM fetch-base AS cbuild
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends build-essential


#################
# Build HxCFE
#################
FROM cbuild AS build-hxcfe

# Pinned commit SHA for the tag HxCFloppyEmulator_V2_16_13_1.
# Update this when upgrading HxCFE.  To find the SHA for a new tag:
#   git ls-remote https://github.com/jfdelnero/HxCFloppyEmulator.git refs/tags/<TAG>
# Current as of 2026-03-26.
ARG HXCFE_SHA=0a8f492d9b96e7c35283cf4ddf629c802f63fcf1

# Disable prompt during package installation
ARG DEBIAN_FRONTEND=noninteractive

# Set number of parallel compiler instances
ARG MINUSJ=-j3

# Build HxCFE
RUN \
	mkdir /build && cd /build && \
	git clone https://github.com/jfdelnero/HxCFloppyEmulator.git && \
	cd HxCFloppyEmulator && git checkout "${HXCFE_SHA}" && \
	cd build && make ${MINUSJ} HxCFloppyEmulator_cmdline && \
	cd /build/HxCFloppyEmulator/build && \
	cp -r lib* /usr/local/lib && \
	cp hxcfe /usr/local/bin && \
	cd / && rm -rf /build


#################
# Build common Rust build image
#################
FROM cbuild AS rustbuild

# Disable prompt during package installation
ARG DEBIAN_FRONTEND=noninteractive

# Update apt repository and install needed packages
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends rustup && \
	rustup default stable


#################
# Build Fluxfox
#################
FROM rustbuild AS build-fluxfox

# Pinned commit SHA — update this when upgrading fluxfox.
# Current as of 2026-03-26; branch: main
ARG FLUXFOX_TAG=32fa0e5dd75346fccaeb466922289deeb12ccccc

# Disable prompt during package installation
ARG DEBIAN_FRONTEND=noninteractive

# Set number of parallel compiler instances
ARG MINUSJ=-j3

RUN	git clone https://github.com/dbalsom/fluxfox && \
	cd fluxfox && \
	git checkout "${FLUXFOX_TAG}" && \
	cargo build -r ${MINUSJ} -p imgviz -p fluxfox_cli && \
	cp target/release/imgviz /usr/local/bin && \
	cp target/release/fluxfox_cli /usr/local/bin


#################
# Build wmf-rs
#################
FROM rustbuild AS build-wmfrs

# Pinned commit SHA — update this when upgrading fluxfox.
# Current as of 2026-03-26; branch: main
ARG WMFRS_TAG=bad045de42e9b4142010cfc62d6995a03b3c65ab

# Above sha is a local fix (for POLYPOLYGON elems) awaiting merge upstream
#ARG WFMRS_REPO=https://github.com/mythrnr/wmf-rs.git
ARG WFMRS_REPO=https://github.com/arcology-digipres/wmf-rs.git

# Disable prompt during package installation
ARG DEBIAN_FRONTEND=noninteractive

# Set number of parallel compiler instances
ARG MINUSJ=-j3

RUN --mount=type=ssh --mount=type=secret,id=github_token \
    --mount=type=bind,source=worker/build,target=/run/tool-build \
    sh /run/tool-build/clone-tool.sh "${WFMRS_REPO}" "${WMFRS_TAG}" /src/wmf-rs
WORKDIR /src/wmf-rs
RUN cargo build ${MINUSJ} -r -p wmf-cli && \
	cp target/release/wmf-cli /usr/local/bin


#################
# Build Acorn filesystem extractor (no Lazarus/FPC toolchain).
#################
FROM rustbuild AS build-acornfsextract
ARG MINUSJ=-j3
ARG ACORNFSEXTRACT_REPO=https://github.com/arcology-digipres/acornfsextract.git
ARG ACORNFSEXTRACT_VERSION=c7393c4ef7b5be1d2c49a1987d801e0bce67ffca
RUN --mount=type=ssh --mount=type=secret,id=github_token \
    --mount=type=bind,source=worker/build,target=/run/tool-build \
    sh /run/tool-build/clone-tool.sh "${ACORNFSEXTRACT_REPO}" "${ACORNFSEXTRACT_VERSION}" /src/acornfsextract
WORKDIR /src/acornfsextract
RUN cargo build --release --locked ${MINUSJ} && \
    install -m755 target/release/acornfsextract /usr/local/bin/acornfsextract


#################
# Build the read-only RISC iX UFS1 extractor.
#################
FROM rustbuild AS build-ufsreader
ARG MINUSJ=-j3
ARG UFSREADER_REPO=https://github.com/arcology-digipres/ufsreader.git
ARG UFSREADER_VERSION=41c7cf29c98fb2afb12167bd224debf3e887cff3
RUN --mount=type=ssh --mount=type=secret,id=github_token \
    --mount=type=bind,source=worker/build,target=/run/tool-build \
    sh /run/tool-build/clone-tool.sh "${UFSREADER_REPO}" "${UFSREADER_VERSION}" /src/ufsreader
WORKDIR /src/ufsreader
RUN cargo build --release --locked ${MINUSJ} && \
    install -m755 target/release/ufsreader /usr/local/bin/ufsreader


#################
# Build local extraction tools
#################
FROM cbuild AS build-arcology-tools

# Disable prompt during package installation
ARG DEBIAN_FRONTEND=noninteractive

COPY worker/tools /src

RUN \
    cd /src && \
    gcc -O3 -o /usr/local/bin/fcfs2raw fcfs2raw.c


#################
# Build scotch (Acorn Replay encoder/decoder/transcoder)
#################
FROM cbuild AS build-scotch

# Pinned commit SHA — update this when upgrading scotch.
# To find the SHA for a new commit:
#   git ls-remote https://github.com/arcology-digipres/scotch.git refs/heads/main
# Current as of 2026-06-25; branch: main.  Must be a revision with NUT muxer
# support (--output-format nut), which the worker now relies on.
ARG SCOTCH_VERSION=9ba9ee176d19fa889c3fb6cde83e4e8f7ab34717
ARG SCOTCH_REPO=https://github.com/arcology-digipres/scotch.git

# Disable prompt during package installation
ARG DEBIAN_FRONTEND=noninteractive

# Set number of parallel compiler instances
ARG MINUSJ=-j3

RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends cmake

# scotch is pure C11 + libm (vendored ARM emulator); no third-party runtime deps.
# We only need the transcoder (Replay -> NUT muxed video+audio) and the inspector.
RUN --mount=type=ssh --mount=type=secret,id=github_token \
    --mount=type=bind,source=worker/build,target=/run/tool-build \
    sh /run/tool-build/clone-tool.sh "${SCOTCH_REPO}" "${SCOTCH_VERSION}" /src/scotch
WORKDIR /src/scotch
RUN cmake -S . -B build -DCMAKE_BUILD_TYPE=Release && \
    cmake --build build ${MINUSJ} --target replay-transcode replay-inspect && \
    cp build/replay-transcode /usr/local/bin/ && \
    cp build/replay-inspect /usr/local/bin/


#################
# Build riscosarc
#################
FROM fetch-base AS build-riscosarc

# Pinned commit SHA — update this when upgrading riscosarc.
# Current as of 2026-09-25
ARG RISCOSARC_VERSION=dd68c1ae98a55ae3991fcb3ff2ec04cbc2057bc1
ARG RISCOSARC_REPO=https://github.com/mjwoodcock/riscosarc.git
#ARG RISCOSARC_REPO=https://github.com/philpem/riscosarc.git

ARG DEBIAN_FRONTEND=noninteractive

RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends default-jdk-headless

# Clone and build riscosarc
RUN --mount=type=ssh --mount=type=secret,id=github_token \
    --mount=type=bind,source=worker/build,target=/run/tool-build \
    sh /run/tool-build/clone-tool.sh "${RISCOSARC_REPO}" "${RISCOSARC_VERSION}" /src/riscosarc
WORKDIR /src/riscosarc
RUN mkdir build && \
    javac -d ./build *.java riscos/archive/*.java riscos/archive/container/*.java && \
    ( cd build && jar --create --file ../riscosarc.jar --main-class riscosarc * ) && \
    cp riscosarc.jar /usr/local/bin/

COPY worker/tools/riscosarc /usr/local/bin/


#################
# Build TBAFS extractor
#################
FROM fetch-base AS build-tbafs

# Pinned commit SHA — update this when upgrading tbafs.
# Current as of 2026-03-26; branch: main
ARG TBAFS_VERSION=e91ef8ed7b83a77db52e342b752df282772b8838

ARG DEBIAN_FRONTEND=noninteractive

# Clone and build tbafs extractor
RUN git clone https://github.com/mattgodbolt/tbafs.git /src/tbafs && \
    cd /src/tbafs && git checkout "${TBAFS_VERSION}" && \
    cp tbafs.py /usr/local/bin/tbafs-extractor


#################
# Download unpackaged external tools
#################
FROM fetch-base AS get-external
ARG DEBIAN_FRONTEND=noninteractive

# Install the vibe2svg converters from Dexvert
ARG DEXVERT_SHA=64225a11efdc76c3be1c61d6a89504655749fc94
RUN mkdir -p /opt/dexvert && \
	wget https://raw.githubusercontent.com/Sembiance/dexvert/${DEXVERT_SHA}/bin/vibe2svg/emf/emf.py -O /opt/dexvert/emf2svg.py && \
	chmod +x /opt/dexvert/*.py


#################
# Fetch drawfile_render at the pinned revision.
#################
FROM fetch-base AS fetch-drawfile-render

# philpem fork with signed-coordinate and spritefile fixes.
ARG DRAWFILE_RENDER_SHA=44fc20c2afbe9215a0f22e1bbfab5f499d8c1766
ARG DRAWFILE_RENDER_REPO=https://github.com/arcology-digipres/drawfile-render
#ARG DRAWFILE_RENDER_SHA=7834d3bb626e68a51f49da145978d296599bc24d
#ARG DRAWFILE_RENDER_REPO=https://github.com/dcf21/drawfile-render.git
# Do not fetch drawfile-render's own riscos-free-fonts submodule: the worker
# image installs one shared copy from worker/build/fonts and links it in below.
RUN --mount=type=ssh --mount=type=secret,id=github_token \
    --mount=type=bind,source=worker/build,target=/run/tool-build \
    sh /run/tool-build/clone-tool.sh "${DRAWFILE_RENDER_REPO}" "${DRAWFILE_RENDER_SHA}" /opt/drawfile_render
RUN find /opt/drawfile_render -name .git -prune -exec rm -rf {} +

# Convert and validate optional fonts in a build stage. Only the selected
# faces and the generated map are copied into the final worker image.
FROM ubuntu-base AS collect-document-fonts
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
        p7zip-full python3 python3-yaml fontforge-nox fontforge-extras fontconfig
COPY arcology_shared/__init__.py arcology_shared/fontconfig.py arcology_shared/riscos_text.py /font-tools/arcology_shared/
RUN --mount=type=bind,source=worker/build,target=/font-input \
    PYTHONPATH=/font-tools python3 /font-input/collect_fonts.py \
        /font-input/font-archives /font-input/font-mapping.yaml /font-input/font-discs.yaml /font-output

#################
# Assemble final image with tools + worker
#################

FROM ubuntu-base AS runtime-deps

LABEL maintainer="philpem@philpem.me.uk"
LABEL version="0.1"
LABEL description="Arcology analysis worker"

# Disable prompt during package installation
ARG DEBIAN_FRONTEND=noninteractive

# Install runtime dependencies:
# - python3, python3-pip, python3-requests: for Greaseweazle and worker
# - p7zip-full: for file extraction and safely validated 7z/ARJ archives
# - zstd, gzip, bzip2, xz-utils: for decompression
# - unzip, unrar: for ZIP and RAR archives
# - tar: for TAR archives
# - util-linux: for sfdisk (partition detection)
# - file: GNU File for file format identification (TODO, look at replacing with Dexvert)
# - fdisk: For sfdisk - used to carve up PC partitions
# - default-jre: Java JRE for riscosarc
# - ffmpeg: re-encode scotch's NUT-muxed Replay stream into MP4 (REPLAY_PROCESS);
#           ffprobe (shipped with it) reports the muxed audio track; also the
#           basis for future AVI/other-container output
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
	--mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
	sed -i '/^Components:/ s/$/ multiverse/' /etc/apt/sources.list.d/ubuntu.sources && \
	apt-get update && apt-get install -y \
		python3 python3-pip python3-dev python3-requests python3-numpy python3-boto3 git \
		p7zip-full zstd gzip bzip2 xz-utils \
		unzip unrar tar util-linux \
		lhasa \
		file fdisk \
		default-jre \
		antiword catdoc poppler-utils unrtf \
		ffmpeg \
		libcairo2 libfontconfig1 fontconfig python3-cairo python3-cairocffi python3-pillow \
		libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 \
		imagemagick \
		fonts-freefont-ttf fonts-urw-base35 fonts-lmodern \
		scour

# Install Greaseweazle for disk image conversion.
# Pinned to a specific commit SHA; update when upgrading (was: @latest).
# Current as of 2026-04-01.
ARG GREASEWEAZLE_VERSION=26690f89967d519e0106ab9566019a026b920bb4
RUN python3 -m pip install --break-system-packages \
	git+https://github.com/keirf/greaseweazle@${GREASEWEAZLE_VERSION}

# RISC OS Impression document conversion (pure Python, MIT).  Pinned to a
# specific commit SHA; update when upgrading.
ARG RISCOS_IMPRESSION_VERSION=7df1c69c5a761d295ca916dc52fe9b7e2d5bf80b
RUN python3 -m pip install --break-system-packages \
	"git+https://github.com/arcology-digipres/riscos-impression@${RISCOS_IMPRESSION_VERSION}"

# EasiWriter / TechWriter text extraction via a standalone GPL-3.0-or-later tool.
ARG TECHWRITER_VERSION=3ca978e987e2dff04acd4a963ad1623360265b0b
RUN python3 -m pip install --break-system-packages \
	"https://codeload.github.com/arcology-digipres/dboddie-techwriter/tar.gz/${TECHWRITER_VERSION}"

# Use the print CSS features needed by the 1st Word Plus PDF renderer.
RUN python3 -m pip install --break-system-packages "weasyprint>=67" && \
    python3 -c 'from weasyprint import HTML; assert HTML(string="<p>PDF check</p>").write_pdf().startswith(b"%PDF-")'

# Install Sentry SDK for error and performance reporting (optional; enabled by SENTRY_DSN env var).
RUN python3 -m pip install --break-system-packages 'sentry-sdk~=3.0.0'

# Install py-tlsh for optional byte-level fuzzy hashing (near-duplicate file
# detection).  Optional dependency — the code degrades gracefully if absent.
RUN python3 -m pip install --break-system-packages py-tlsh

# Make spritefile (bundled in drawfile_render repo) importable by the worker
ENV PYTHONPATH="/opt/drawfile_render"

# Set locale so that unzip -O iso-8859-1 can output correctly-encoded UTF-8
# filenames. Without this, the default C locale causes unzip to fail the
# charset conversion from ISO-8859-1 to the target encoding.
ENV LANG=C.UTF-8

# Clean up build dependencies
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get -y remove python3-dev git && apt-get -y autoremove

# Changing a compiled tool must not invalidate runtime APT/Python dependencies.
FROM runtime-deps AS worker
COPY --from=fetch-drawfile-render /opt/drawfile_render /opt/drawfile_render
COPY --from=build-hxcfe /usr/local/bin/hxcfe /usr/local/bin/
COPY --from=build-hxcfe /usr/local/lib/lib* /usr/local/lib/
COPY --from=build-fluxfox /usr/local/bin/imgviz /usr/local/bin/
COPY --from=build-fluxfox /usr/local/bin/fluxfox_cli /usr/local/bin/
COPY --from=build-acornfsextract /usr/local/bin/acornfsextract /usr/local/bin/
COPY --from=build-ufsreader /usr/local/bin/ufsreader /usr/local/bin/
COPY --from=build-arcology-tools /usr/local/bin/fcfs2raw /usr/local/bin/
COPY --from=build-riscosarc /usr/local/bin/riscosarc.jar /usr/local/bin/
COPY --from=build-riscosarc /usr/local/bin/riscosarc /usr/local/bin/
COPY --from=build-tbafs /usr/local/bin/tbafs-extractor /usr/local/bin/
COPY --from=build-scotch /usr/local/bin/replay-transcode /usr/local/bin/
COPY --from=build-scotch /usr/local/bin/replay-inspect /usr/local/bin/
# Freeware Acorn Replay decompressor modules, run under scotch's ARM simulator.
COPY --from=build-scotch /src/scotch/vendor/armovie-codecs/ /usr/local/share/armovie-codecs/
COPY --from=build-wmfrs /usr/local/bin/wmf-cli /usr/local/bin/
COPY --from=get-external /opt/dexvert/emf2svg.py /opt/dexvert/
RUN ldconfig

# Copy worker script, package, and shared module
WORKDIR /app
COPY worker/worker.py .
COPY worker/arcworker/ ./arcworker/
COPY arcology_shared/ ./arcology_shared/

# Shared RISC OS fonts and RISC OS-name -> local-candidate mappings.  Install
# them under the system font directory so all fontconfig-aware tools in the
# image can use them (not just Impression and DrawFile); the mapping file lets
# Impression resolve its RISC OS names and configure_fonts.py adds fontconfig
# aliases for RISC OS family names mapped to differently-named local fonts.
# worker/build/fonts/riscos-free-fonts is the redistributable standard-font
# submodule; licensed/local fonts and font-mapping.json live alongside it in
# the (gitignored) build directory.
COPY worker/build/fonts/ /opt/arcology-bundled-fonts/
# Load generated defaults before local overrides. Both renderers use this order.
COPY --from=collect-document-fonts /font-output/ /usr/local/share/fonts/arcology-defaults/
ENV RISCOS_IMPRESSION_FONT_DIR=/usr/local/share/fonts/arcology-defaults:/usr/share/fonts/arcology
COPY worker/build/configure_fonts.py /app/configure_fonts.py
RUN ln -s /opt/arcology-bundled-fonts /usr/share/fonts/arcology && \
    python3 /app/configure_fonts.py && \
    fc-cache -f
# drawfile-render registers this path with fontconfig before using native
# family names. Point it at the active tree even if the mount has no submodule.
RUN rm -rf /opt/drawfile_render/riscos-free-fonts && \
    mkdir -p /opt/drawfile_render/riscos-free-fonts && \
    ln -s /usr/share/fonts/arcology /opt/drawfile_render/riscos-free-fonts/Fonts

# Environment variables (override at runtime)
ENV ARCOLOGY_API=http://host.docker.internal:5000/api
ENV UPLOAD_DIR=/data/uploads
ENV OUTPUT_DIR=/data/outputs
ENV POLL_INTERVAL=10
ENV LOG_LEVEL=INFO
ENV TOOL_TIMEOUT=3600
# Acorn Replay decompressor modules for transcoding compressed codecs, bundled
# from scotch above. Override to point at a different module set if needed.
# See doc/REPLAY_TRANSCODE.md.
ENV REPLAY_MODULES_DIR=/usr/local/share/armovie-codecs

# Create data directories
RUN mkdir -p /data/uploads /data/outputs

# Run worker
CMD ["python3", "worker.py"]
