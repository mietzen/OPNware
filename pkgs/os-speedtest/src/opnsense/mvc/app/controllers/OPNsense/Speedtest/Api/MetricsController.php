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

class MetricsController extends SpeedtestApiControllerBase
{
    private function readParam(string $name, $default = '')
    {
        if ($this->request->isPost()) {
            $val = $this->request->getPost($name);
            return ($val !== null) ? $val : $default;
        }
        $val = $this->request->get($name);
        return ($val !== null) ? $val : $default;
    }

    /**
     * Read an integer request parameter: must match ^[0-9]+$ and is clamped
     * into [$min, $max]; invalid input falls back to $default.
     */
    private function readIntParam(string $name, int $default, int $min, int $max): int
    {
        $raw = trim((string)$this->readParam($name, (string)$default));
        if (!preg_match('/^[0-9]+$/', $raw)) {
            return $default;
        }
        $val = (int)$raw;
        if ($val < $min) {
            return $min;
        }
        if ($val > $max) {
            return $max;
        }
        return $val;
    }

    public function queryAction()
    {
        $since = $this->readIntParam('since', 0, 0, 9999999999);
        $until = $this->readIntParam('until', 0, 0, 9999999999);
        $limit = $this->readIntParam('limit', 1000, 1, 5000);
        $offset = $this->readIntParam('offset', 0, 0, 100000000);

        $order = strtolower(trim((string)$this->readParam('order', 'desc')));
        if ($order !== 'asc' && $order !== 'desc') {
            $order = 'desc';
        }

        // Params travel via the staged request file (request_query.json), not
        // configd %s parameters (single-placeholder mismatch bug); the result
        // payload comes back via /var/db/os-speedtest/query_result.json.
        return $this->runAction('query', [
            'since' => $since,
            'until' => $until,
            'limit' => $limit,
            'offset' => $offset,
            'order' => $order,
        ]);
    }

    public function statsAction()
    {
        return $this->runAction('stats');
    }

    /**
     * Download the full measurement log as CSV (RFC 4180, chronological).
     *
     * The CSV itself is written by `manage.py export` to
     * /var/db/os-speedtest/export.csv (0600) because configd truncates
     * script_output at 4096 bytes — the payload travels via the result file
     * and is streamed to the browser from here. Returning a string keeps
     * ApiControllerBase::afterExecuteRoute from JSON-encoding it, so the raw
     * headers below survive (same pattern as core NetworkinsightController).
     */
    public function exportAction()
    {
        $res = $this->runAction('export');
        $expected = self::STATE_DIR . '/export.csv';
        if (($res['status'] ?? '') !== 'ok' || ($res['path'] ?? '') !== $expected || !is_file($expected)) {
            $this->response->setStatusCode(500, 'Internal Server Error');
            return [
                'status' => 'error',
                'message' => $res['message'] ?? gettext('CSV export failed'),
            ];
        }

        $csv = file_get_contents($expected);
        if ($csv === false) {
            $this->response->setStatusCode(500, 'Internal Server Error');
            return ['status' => 'error', 'message' => gettext('Cannot read CSV export file')];
        }

        $filename = 'speedtest-metrics-' . date('Ymd-His') . '.csv';
        $this->response->setRawHeader('Content-Type: text/csv; charset=utf-8');
        $this->response->setRawHeader('Content-Disposition: attachment; filename="' . $filename . '"');
        $this->response->setRawHeader('Content-Length: ' . strlen($csv));
        $this->response->setRawHeader('Pragma: no-cache');
        $this->response->setRawHeader('Expires: 0');
        return $csv;
    }
}
