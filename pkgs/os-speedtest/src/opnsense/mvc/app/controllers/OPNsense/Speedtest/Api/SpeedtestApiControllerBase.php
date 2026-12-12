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

namespace OPNsense\Speedtest\Api;

use OPNsense\Base\ApiControllerBase;
use OPNsense\Core\Backend;

abstract class SpeedtestApiControllerBase extends ApiControllerBase
{
    protected const STATE_DIR = '/var/db/os-speedtest';

    /**
     * Execute a configd action under the speedtest namespace and return the
     * payload from /var/db/os-speedtest/<cmd>_result.json (mode 0600).
     *
     * configd truncates script_output at 4096 bytes, so large payloads never
     * travel through stdout: manage.py writes them to the result file and the
     * raw stdout is only used for a tiny ack / error message. A result is only
     * accepted when it carries cmd === $cmd — anything else is a stale response
     * from a previous command and is rejected.
     *
     * @param string $cmd configd action name ([a-z0-9-]+)
     * @param array|null $params optional parameters for actions declaring parameters:%s
     */
    public static function runAction(string $cmd, $params = null): array
    {
        if (!preg_match('/^[a-z0-9-]+$/', $cmd)) {
            return ['status' => 'error', 'message' => gettext('Invalid command')];
        }

        $backend = new Backend();
        $response = $backend->configdRun("speedtest {$cmd}", $params);

        $resultFile = self::STATE_DIR . "/{$cmd}_result.json";
        $result = null;
        if (is_file($resultFile)) {
            $decoded = json_decode((string)file_get_contents($resultFile), true);
            if (is_array($decoded)) {
                $result = $decoded;
            }
        }

        if (is_array($result) && ($result['cmd'] ?? null) === $cmd) {
            return $result;
        }

        // Raw stdout is never trusted as a payload — only as an error hint.
        $stdoutMsg = trim((string)$response);
        if ($stdoutMsg === 'Execute error') {
            $stdoutMsg = '';
        }
        if (is_array($result) && isset($result['message']) && is_string($result['message']) && $result['message'] !== '') {
            $message = gettext('stale or invalid configd response') . ': ' . $result['message'];
        } elseif ($stdoutMsg !== '') {
            $message = $stdoutMsg;
        } else {
            $message = gettext('Empty response from configd');
        }

        return [
            'status' => 'error',
            'message' => $message,
        ];
    }
}
