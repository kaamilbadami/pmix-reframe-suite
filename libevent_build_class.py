# SPDX-FileCopyrightText: 2026 Niccolo Tosato niccolo.tosato@yahoo.it
#
# SPDX-License-Identifier: MIT

import os
import shlex
import sys
import reframe as rfm
import reframe.utility.sanity as sn

from ci.pmix_single_sources import LIBEVENT_VERSION, TARBALL

class fetch_libevent(rfm.RunOnlyRegressionTest):
    descr = "Fetch libevent"
    version = variable(str, value=LIBEVENT_VERSION)
    local = True

    @sanity_function
    def validate_download(self):
        return sn.assert_eq(self.job.exitcode,0)

    @run_before('run')
    def prepare_download(self):
        if self.version != LIBEVENT_VERSION:
            raise ValueError(f'Unsupported libevent version: {self.version}')
        helper = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              'ci', 'pmix_single_sources.py')
        offline = os.environ.get('PMIX_SINGLE_OFFLINE_SOURCES', '')
        self.executable = shlex.quote(os.environ.get('PMIX_PYTHON', sys.executable))
        self.executable_opts = [shlex.quote(helper), 'stage-libevent']
        if offline:
            self.executable_opts = [shlex.quote(helper), 'use', 'libevent', shlex.quote(offline)]


class build_libevent(rfm.CompileOnlyRegressionTest):
    descr = 'Build libevent'
    build_system = 'Autotools'
    build_prefix = variable(str)
    libevent = fixture(fetch_libevent, scope='session')
    @run_before('compile')
    def prepare_build(self):
        self.build_system.config_opts = [f"--prefix={self.stagedir}"]
        tarball = TARBALL
        self.build_prefix = os.path.splitext(os.path.splitext(tarball)[0])[0]
        fullpath = os.path.join(self.libevent.stagedir, tarball)
        self.prebuild_cmds = [
            f'cp {fullpath} {self.stagedir}',
            f'tar xzf {tarball}',
            f'cd {self.build_prefix}'
        ]
        self.build_system.max_concurrency = 8
        self.postbuild_cmds = ['make install']
    
