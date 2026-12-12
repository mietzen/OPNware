<?php

/*
 * Copyright (C) 2026 Nils Stein
 * All rights reserved.
 *
 * Redistribution and use in source and binary forms, with or without
 * modification, are permitted provided that the following conditions are met:
 *
 * 1. Redistributions of source code must retain the above copyright notice,
 *    this list of conditions and the following disclaimer.
 *
 * 2. Redistributions in binary form must reproduce the above copyright
 *    notice, this list of conditions and the following disclaimer in the
 *    documentation and/or other materials provided with the distribution.
 *
 * THIS SOFTWARE IS PROVIDED ``AS IS'' AND ANY EXPRESS OR IMPLIED WARRANTIES,
 * INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY
 * AND FITNESS FOR A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE
 * AUTHOR BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY,
 * OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
 * SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
 * INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
 * CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
 * ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
 * POSSIBILITY OF SUCH DAMAGE.
 */

function speedtest_services()
{
    // Register unconditionally so start/stop/restart controls appear even when stopped.
    $services = [];
    $services[] = [
        'description' => gettext('Speedtest ISP Monitor'),
        'configd' => [
            'restart' => ['speedtest restart'],
            'start' => ['speedtest start'],
            'stop' => ['speedtest stop'],
        ],
        'name' => 'speedtest',
        'pidfile' => '/var/run/os-speedtest/speedtest.pid',
    ];

    return $services;
}

function speedtest_configure()
{
    return [
        'bootup' => ['speedtest_configure_do'],
        'local' => ['speedtest_configure_do'],
    ];
}

function speedtest_configure_do($verbose = false)
{
    global $config;

    $backend = new \OPNsense\Core\Backend();
    $enabled = (string)($config['OPNsense']['speedtest']['general']['enabled'] ?? '1') === '1';

    $backend->configdRun('template reload OPNsense/Speedtest');
    if ($enabled) {
        $backend->configdRun('speedtest start');
    }
}

function speedtest_syslog()
{
    return ['speedtest' => ['facility' => ['speedtest']]];
}

function speedtest_xmlrpc_sync()
{
    $result = [];
    $result[] = [
        'description' => gettext('Speedtest ISP Monitor'),
        'section' => 'OPNsense.speedtest',
        'id' => 'speedtest',
        'services' => ['speedtest'],
    ];

    return $result;
}
