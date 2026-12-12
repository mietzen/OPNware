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
     * Generate a random uuid4 nonce (xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx).
     */
    private static function uuid4(): string
    {
        $data = random_bytes(16);
        $data[6] = chr((ord($data[6]) & 0x0f) | 0x40);
        $data[8] = chr((ord($data[8]) & 0x3f) | 0x80);
        return vsprintf('%s%s-%s-%s-%s-%s%s%s', str_split(bin2hex($data), 4));
    }

    /**
     * Execute a configd action under the speedtest namespace and return the
     * payload from /var/db/os-speedtest/<cmd>_result.json (mode 0600).
     *
     * configd truncates script_output at 4096 bytes, so large payloads never
     * travel through stdout: manage.py writes them to the result file and the
     * raw stdout is only used for a tiny ack / error message.
     *
     * Freshness: every call generates a uuid4 nonce, passes it to manage.py as
     * the leading '--req <nonce>' parameter, and only accepts a result file that
     * carries both cmd === $cmd AND request_id === the nonce — anything else is
     * a stale response from a previous request and is rejected.
     *
     * @param string $cmd configd action name ([a-z0-9-]+)
     * @param array|null $params optional parameters for actions declaring parameters:%s
     *                          (runAction prepends '--req <nonce>' automatically)
     */
    public static function runAction(string $cmd, $params = null): array
    {
        if (!preg_match('/^[a-z0-9-]+$/', $cmd)) {
            return ['status' => 'error', 'message' => gettext('Invalid command')];
        }

        $nonce = self::uuid4();
        if (!preg_match('/^[0-9a-f-]{36}$/', $nonce)) {
            return ['status' => 'error', 'message' => gettext('Failed to generate request nonce')];
        }

        $fullParams = array_merge(['--req', $nonce], is_array($params) ? array_values($params) : []);

        $backend = new Backend();
        $response = $backend->configdRun("speedtest {$cmd}", $fullParams);

        $resultFile = self::STATE_DIR . "/{$cmd}_result.json";
        $result = null;
        if (is_file($resultFile)) {
            $decoded = json_decode((string)file_get_contents($resultFile), true);
            if (is_array($decoded)) {
                $result = $decoded;
            }
        }

        if (is_array($result)
            && ($result['cmd'] ?? null) === $cmd
            && ($result['request_id'] ?? null) === $nonce) {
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
