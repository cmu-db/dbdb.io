#!/bin/sh
# Install the Ubuntu/Debian system packages DBDB.IO needs (dev, production and CI).
# Extra package names given as arguments are installed too, e.g.:
#   scripts/install_packages.sh postgresql
set -eu

PACKAGES="
build-essential
libffi-dev
libpq-dev
python3-dev
postgresql-common-dev
libcairo2
git
git-svn
cvs-fast-export
"
# libcairo2:        OG card / logo rendering (cairosvg)
# git-svn:          collect_repo_info converts SourceForge SVN repositories to git
# cvs-fast-export:  collect_repo_info converts SourceForge CVS archives to git

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  SUDO="sudo"
fi

$SUDO apt-get update
# shellcheck disable=SC2086
$SUDO apt-get install -y $PACKAGES "$@"
