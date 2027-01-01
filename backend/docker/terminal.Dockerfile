FROM maven:3.9-eclipse-temurin-17 AS java_maven

FROM python:3.12-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    PIP_CACHE_DIR=/tmp/.pip \
    PYTHONUSERBASE=/tmp/.pip/user \
    npm_config_cache=/tmp/.npm \
    JAVA_HOME=/opt/java/openjdk \
    MAVEN_HOME=/usr/share/maven \
    MAVEN_OPTS="-Djansi.mode=off -Dorg.fusesource.jansi.disable=true" \
    PATH="/opt/java/openjdk/bin:/usr/share/maven/bin:/tmp/.pip/user/bin:/tmp/.npm-global/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# Core developer CLI tools + Python/C build toolchain
RUN apt-get update && apt-get install -y --no-install-recommends \
      bash \
      ca-certificates \
      curl \
      wget \
      git \
      nano \
      vim-tiny \
      less \
      jq \
      unzip \
      zip \
      tar \
      procps \
      findutils \
      grep \
      sed \
      gawk \
      gcc \
      g++ \
      make \
    && rm -rf /var/lib/apt/lists/*

# Node.js 20 LTS (node, npm, npx)
RUN curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# Eclipse Temurin JDK 17 + Apache Maven 3.9 (reused directly from cached image)
COPY --from=java_maven /opt/java/openjdk /opt/java/openjdk
COPY --from=java_maven /usr/share/maven /usr/share/maven
RUN printf '#!/bin/sh\nmkdir -p /tmp/.m2/repository\nexport MAVEN_OPTS="${MAVEN_OPTS} -Duser.home=/tmp -Dmaven.repo.local=/tmp/.m2/repository"\nexec /usr/share/maven/bin/mvn -Dmaven.repo.local=/tmp/.m2/repository "$@"\n' > /usr/local/bin/mvn \
    && chmod +x /usr/local/bin/mvn \
    && sed -i 's|</settings>|  <localRepository>/tmp/.m2/repository</localRepository>\n</settings>|' /usr/share/maven/conf/settings.xml \
    && node --version && npm --version && python --version && git --version && java -version && mvn --version

# Configure clean writable global npm prefix for unprivileged container user (65534:65534)
ENV npm_config_prefix=/tmp/.npm-global

WORKDIR /workspace
CMD ["bash"]
