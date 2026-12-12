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
     * Atomically stage a JSON payload for a configd action into
     * /var/db/os-speedtest/request_<cmd>.json (mode 0600 — umask 0077 makes the
     * tmp file 0600 from creation; tmp+rename makes the write atomic).
     *
     * Payloads travel via staged files because configd action templates support
     * exactly ONE %s placeholder: passing more parameters than placeholders
     * raises TypeError('Parameter mismatch') and the command never runs. The
     * 4KB socket-message limit is avoided the same way (learned bug, cf.
     * os-logwatch's stageRequest).
     *
     * @return string|null the embedded request_id nonce, or null on failure
     */
    public static function stageRequest(string $cmd, array $payload): ?string
    {
        if (!preg_match('/^[a-z0-9-]+$/', $cmd)) {
            return null;
        }

        if (!is_dir(self::STATE_DIR) && !@mkdir(self::STATE_DIR, 0755, true)) {
            return null;
        }

        $path = self::STATE_DIR . '/request_' . $cmd . '.json';
        $tmp = $path . '.' . getmypid() . '.tmp';
        $oldUmask = umask(0077);
        $written = file_put_contents($tmp, json_encode($payload)) !== false;
        umask($oldUmask);
        if (!$written) {
            @unlink($tmp);
            return null;
        }

        chmod($tmp, 0600);
        if (!rename($tmp, $path)) {
            @unlink($tmp);
            return null;
        }

        return $payload['request_id'] ?? null;
    }

    /**
     * Execute a configd action under the speedtest namespace and return the
     * payload from /var/db/os-speedtest/<cmd>_result.json (mode 0600).
     *
     * The action is invoked WITHOUT configd parameters; the request payload
     * (params + fresh uuid4 nonce) is staged to request_<cmd>.json first and
     * consumed by manage.py. configd truncates script_output at 4096 bytes, so
     * large payloads never travel through stdout: manage.py writes them to the
     * result file and raw stdout is only used for a tiny ack / error message.
     *
     * Freshness: a result file is only accepted when it carries both
     * cmd === $cmd AND request_id === the nonce staged for this call — anything
     * else is a stale response from a previous request and is rejected.
     *
     * @param string $cmd configd action name ([a-z0-9-]+)
     * @param array $params action parameters (assoc array), staged via request file
     */
    public static function runAction(string $cmd, array $params = []): array
    {
        if (!preg_match('/^[a-z0-9-]+$/', $cmd)) {
            return ['status' => 'error', 'message' => gettext('Invalid command')];
        }

        $nonce = self::uuid4();
        if (!preg_match('/^[0-9a-f-]{36}$/', $nonce)) {
            return ['status' => 'error', 'message' => gettext('Failed to generate request nonce')];
        }

        $staged = self::stageRequest($cmd, [
            'cmd' => $cmd,
            'request_id' => $nonce,
            // empty PHP array would json_encode as [] — force an object so the
            // python side always sees a dict
            'params' => empty($params) ? new \stdClass() : $params,
        ]);
        if ($staged === null) {
            return ['status' => 'error', 'message' => gettext('Cannot stage request payload for configd')];
        }

        $backend = new Backend();
        $response = $backend->configdRun("speedtest {$cmd}");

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
