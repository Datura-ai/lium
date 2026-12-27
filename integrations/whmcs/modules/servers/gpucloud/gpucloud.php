<?php
/** GPU Cloud for WHMCS. MIT license, see README.md. */

use WHMCS\Billing\Invoice\Item;
use WHMCS\Service\Service;

if (!defined('WHMCS')) {
    exit;
}

function gpucloud_MetaData()
{
    return ['DisplayName' => 'GPU Cloud', 'APIVersion' => '1.1', 'RequiresServer' => true];
}

function gpucloud_ConfigOptions()
{
    return [
        'GPU model' => ['Type' => 'text', 'Size' => 36, 'Description' => 'Exact machine name or GPU class'],
        'GPU count' => ['Type' => 'text', 'Size' => 4, 'Default' => '1'],
        'Maximum USD per GPU-hour' => ['Type' => 'text', 'Size' => 10],
        'Tier' => ['Type' => 'dropdown', 'Options' => 'Secure,FLEX,Spot', 'Default' => 'Secure'],
        'Docker image or template ID' => ['Type' => 'text', 'Size' => 50, 'Description' => 'Public image reference or template UUID'],
        'Allowed countries' => ['Type' => 'text', 'Size' => 28, 'Description' => 'Country codes, e.g. US,CA. Blank allows all.'],
        'Minimum reliability score' => ['Type' => 'text', 'Size' => 6, 'Default' => '0', 'Description' => '0–100'],
    ];
}

final class GpuCloudError extends RuntimeException
{
    public function __construct(string $message, int $status = 0, public string $reason = '')
    {
        parent::__construct($message, $status);
    }

    public static function explain(Throwable $e): string
    {
        return $e instanceof self ? $e->getMessage() : 'Could not process the GPU service in WHMCS.';
    }
}

final class GpuCloud
{
    private const API = 'https://lium.io/api';

    public function __construct(private string $key) {}

    public function call(string $method, string $path, ?array $body = null, array $headers = []): array
    {
        if ($this->key === '') {
            throw new GpuCloudError('Enter the API key in the server Password field.');
        }
        $ch = curl_init(self::API . $path);
        curl_setopt_array($ch, [
            CURLOPT_CUSTOMREQUEST => $method,
            CURLOPT_HTTPHEADER => array_merge([
                'X-API-Key: ' . $this->key, 'Accept: application/json', 'Content-Type: application/json',
            ], $headers),
            CURLOPT_RETURNTRANSFER => true,
            CURLOPT_ENCODING => '',
            // The API refuses requests without a user agent.
            CURLOPT_USERAGENT => 'gpucloud-whmcs/1.0',
            CURLOPT_TIMEOUT => 45,
        ]);
        if ($body !== null) {
            curl_setopt($ch, CURLOPT_POSTFIELDS, json_encode((object) $body, JSON_THROW_ON_ERROR));
        }
        $raw = curl_exec($ch);
        $status = (int) curl_getinfo($ch, CURLINFO_RESPONSE_CODE);
        // Even a successful response can contain account, SSH or notebook credentials.
        logModuleCall('gpucloud', "$method $path", ['X-API-Key' => '***'],
            ['HTTP' => $status, 'curl' => curl_errno($ch)], '', [$this->key]);

        $data = is_string($raw) ? json_decode($raw, true) : null;
        if ($status === 204 || ($method === 'DELETE' && $status === 404)) {
            return [];
        }
        if ($status >= 200 && $status < 300 && is_array($data) && ($data['success'] ?? true) !== false) {
            return $data;
        }
        $code = $data['error']['code'] ?? '';
        $message = match (true) {
            $status === 401 => 'API key rejected (401). Check the server Password.',
            $code === 'API_KEY_BUDGET_EXCEEDED' => 'The server API key has exhausted its budget.',
            $status === 402, $code === 'insufficient_balance' => 'Insufficient account balance. Fund the server account and retry.',
            $status === 403 => 'Access denied (403). Check account permissions and API key scopes.',
            $status === 404 => 'The requested GPU resource was not found.',
            $code === 'price_changed' => 'The GPU price rose before checkout. No rental was accepted.',
            $code === 'node_unavailable', $code === 'spot_offer_gone' => 'The selected GPU offer is no longer available.',
            $status === 429 => 'Too many API requests (429). Wait before retrying.',
            $status === 0 => 'The GPU API did not respond.',
            default => "GPU API request failed (HTTP $status).",
        };
        throw new GpuCloudError($message, $status, $code);
    }

    public function select(array $p): array
    {
        $model = trim($p['configoption1']);
        $count = (int) $p['configoption2'];
        $cap = (float) $p['configoption3'];
        $tier = strtolower(($p['configoption4'] ?? '') ?: 'Secure');
        $countries = preg_split('/[\s,]+/', strtoupper($p['configoption6'] ?? ''), -1, PREG_SPLIT_NO_EMPTY);
        $floor = (float) ($p['configoption7'] ?? 0);
        $best = null;
        foreach ($this->call('GET', '/executors?view=summary') as $node) {
            $native = $node['tier'] ?? '';
            $offer = $tier === 'spot' && $native === 'secure' && isset($node['spot_price_per_gpu']);
            $price = $node[$offer ? 'spot_price_per_gpu' : 'price_per_gpu'] ?? null;
            $whole = $node['gpu_count'] ?? 0;
            $free = $node['available_gpu_count'] ?? $whole;
            // A Secure purchase here would evict an existing Spot rental.
            if ($tier === 'secure' && !empty($node['spot_offer_only'])) {
                continue;
            }
            // With Jupyter off the SSH-only minimum applies. A null minimum means whole node.
            $min = array_key_exists('min_gpu_count_for_ssh_only_rental', $node)
                ? $node['min_gpu_count_for_ssh_only_rental'] : ($node['min_gpu_count_for_rental'] ?? null);
            if ((!$offer && $native !== $tier)
                || (strcasecmp($model, $node['machine_name'] ?? '') && strcasecmp($model, $node['gpu_class'] ?? '')
                    && strcasecmp($model, $node['gpu_class_display'] ?? ''))
                || $count > $free || $count > $whole || $count < ($min ?? $whole)
                || $price === null || $price > $cap || ($best && $price >= $best['price'])
                || isset($node['removal_at']) || isset($node['scheduled_notice']) || !empty($node['frequent_rent_failures'])
                || ($countries && !in_array(strtoupper($node['location']['country_code'] ?? ''), $countries, true))
                || ($node['reliability_score'] ?? 0) < $floor) {
                continue;
            }
            $best = ['node' => $node['id'], 'price' => $price, 'offer' => $offer, 'count' => $count];
        }
        if (!$best) {
            throw new GpuCloudError('No free GPUs match this product at the configured price. Nothing was rented.');
        }
        // The API accepts exactly one cent above expected. Make its upper bound the listing itself.
        if ($best['price'] <= 0.01) {
            throw new GpuCloudError('The API cannot lock a quote of one cent or less per GPU-hour. Nothing was rented.');
        }
        return $best;
    }

    public function locate(string $name): ?string
    {
        // /pods does not expose customer_ref. Only look up our saved pending order.
        $ids = [];
        foreach ($this->call('GET', '/pods') as $pod) {
            if ($pod['pod_name'] === $name) {
                $ids[] = $pod['id'];
            }
        }
        if (count($ids) > 1) {
            throw new GpuCloudError('Multiple pods have this order name. Identify the correct pod in the account.');
        }
        return $ids[0] ?? null;
    }
}

function gpucloud_TestConnection(array $params)
{
    try {
        $account = (new GpuCloud($params['serverpassword']))->call('GET', '/users/me');
        return ['success' => isset($account['id']), 'error' => isset($account['id']) ? '' : 'No account ID in response.'];
    } catch (Throwable $e) {
        return ['success' => false, 'error' => GpuCloudError::explain($e)];
    }
}

function gpucloud_CreateAccount(array $params)
{
    try {
        $props = $params['model']->serviceProperties;
        if ($props->get('GPU Pod ID')) {
            return 'success';
        }
        $api = new GpuCloud($params['serverpassword']);
        $ref = (string) $params['serviceid'];
        $order = json_decode($props->get('GPU Order') ?: '{}', true, 512, JSON_THROW_ON_ERROR);
        if (isset($order['name'])) {
            $found = $api->locate($order['name']);
            if ($found) {
                $props->save(['GPU Pod ID' => $found]);
                return 'success';
            }
        }
        $ssh = trim($params['customfields']['SSH Public Key'] ?? '');
        $image = trim($params['configoption5'] ?? '');
        if (!preg_match('/^((?:ssh-|ecdsa-|sk-)\S+)\s+([A-Za-z0-9+\/=]+)(?:[ \t]+[^\r\n]*)?$/D', $ssh, $parts)) {
            return 'Enter one OpenSSH public key in the SSH Public Key field.';
        }
        if ($image === '' || !trim($params['configoption1']) || (int) $params['configoption2'] < 1
            || (float) $params['configoption3'] <= 0) {
            return 'Set the GPU model, count, highest USD per GPU-hour and image or template in Module Settings.';
        }
        $public = $parts[1] . ' ' . $parts[2]; // Discard the optional personal comment.
        $generation = $order['generation'] ?? 1;
        $key = "gpucloud-$ref-$generation";
        if (!isset($order['name'])) {
            $order = $api->select($params) + [
                'name' => $key . '-' . substr(hash('sha256', $public . $key), 0, 12),
                'generation' => $generation, 'since' => $order['since'] ?? gmdate('Y-m-d'),
            ];
            // Persist the selected route and quote before sending anything that can rent.
            $props->save(['GPU Order' => json_encode($order, JSON_THROW_ON_ERROR)]);
        }
        $body = [
            'pod_name' => $order['name'], 'gpu_count' => $order['count'], 'user_public_key' => [$public],
            'expected_price_per_gpu_hour' => round($order['price'] - 0.01, 12),
            'rent_as_spot' => $order['offer'], 'enable_jupyter' => false,
            'enable_backups' => false, 'move_on_failed_start' => false,
        ];
        if (preg_match('/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i', $image)) {
            $body['template_id'] = $image;
        } else {
            $body['dockerfile_content'] = "FROM $image\n";
        }
        try {
            $result = $api->call('POST', '/executors/' . rawurlencode($order['node']) . '/rent',
                $body, ["X-Customer-Ref: $ref", "Idempotency-Key: $key"]);
            $id = $result['pod_id'] ?? null;
        } catch (GpuCloudError $e) {
            if ($e->getCode() >= 400 && $e->getCode() < 500 && !str_starts_with($e->reason, 'idempotency_')) {
                // A definite refusal lets the next Create choose a fresh offer under the same key.
                unset($order['name'], $order['node']);
                $props->save(['GPU Order' => json_encode($order)]);
                throw $e;
            }
            $id = null;
        }
        if (!$id) {
            try {
                $id = $api->locate($order['name']);
            } catch (Throwable $e) {
                return 'Rent outcome unknown. ' . GpuCloudError::explain($e);
            }
            if (!$id) {
                return 'Rent outcome unknown. No matching pod is visible yet. Create will look again before retrying the same order.';
            }
        }
        $props->save(['GPU Pod ID' => $id]);
        return 'success';
    } catch (Throwable $e) {
        return GpuCloudError::explain($e);
    }
}

function gpucloud_TerminateAccount(array $params)
{
    try {
        $props = $params['model']->serviceProperties;
        $id = $props->get('GPU Pod ID');
        $order = json_decode($props->get('GPU Order') ?: '{}', true, 512, JSON_THROW_ON_ERROR);
        $api = new GpuCloud($params['serverpassword']);
        if (!$id && isset($order['name'])) {
            $id = $api->locate($order['name']);
            if (!$id) {
                return 'An earlier rent is unresolved. No matching pod is visible yet.';
            }
        }
        if ($id) {
            $api->call('DELETE', '/pods/' . rawurlencode($id));
            $order['generation'] = ($order['generation'] ?? 1) + 1;
            unset($order['name'], $order['node']);
            $props->save(['GPU Order' => json_encode($order), 'GPU Pod ID' => '', 'GPU Alert' => '']);
        }
        return 'success';
    } catch (Throwable $e) {
        return GpuCloudError::explain($e);
    }
}

function gpucloud_SuspendAccount(array $params)
{
    return 'Lium has no pause. Keeping the pod continues to cost money. No action was taken.';
}

function gpucloud_UnsuspendAccount(array $params)
{
    return gpucloud_SuspendAccount($params);
}

function gpucloud_AdminCustomButtonArray()
{
    return ['Reboot' => 'reboot'];
}

function gpucloud_ClientAreaCustomButtonArray()
{
    return gpucloud_AdminCustomButtonArray();
}

function gpucloud_reboot(array $params)
{
    try {
        $id = $params['model']->serviceProperties->get('GPU Pod ID');
        if (!$id) {
            return 'No server is assigned yet.';
        }
        (new GpuCloud($params['serverpassword']))->call('POST', '/pods/' . rawurlencode($id) . '/reboot', []);
        return 'success';
    } catch (Throwable $e) {
        return 'Could not restart the server. Please contact support.';
    }
}

/** Both the service page and the daily import can observe a change in state. */
function gpucloud_problem($service, string $state): string
{
    $message = match ($state) {
        'BROKEN' => 'Your server stopped unexpectedly and the rental has ended. Please contact support.',
        'FAILED' => 'Your server started but SSH is unavailable. Please contact support.',
        'CREATION_FAILED' => 'Your server could not start. Please contact support.',
        default => '',
    };
    $props = $service->serviceProperties;
    $previous = (string) $props->get('GPU Alert');
    if (!$message && $previous !== '') {
        $props->save(['GPU Alert' => '']);
    } elseif ($message && $previous !== $state) {
        $subject = "GPU service #{$service->id} entered $state";
        logActivity($subject);
        try {
            $notice = localAPI('SendAdminEmail', [
                'type' => 'system', 'customsubject' => $subject,
                'custommessage' => $subject . '. Open the service in WHMCS to review the pod.',
            ]);
            if (($notice['result'] ?? '') === 'success') {
                $props->save(['GPU Alert' => $state]);
            }
        } catch (Throwable $e) {
            // The activity entry remains available when mail delivery fails.
        }
    }
    return $message;
}

function gpucloud_ClientArea(array $params)
{
    try {
        $service = $params['model'];
        $id = $service->serviceProperties->get('GPU Pod ID');
        if (!$id) {
            return '<p>No server is assigned yet.</p>';
        }
        $pod = (new GpuCloud($params['serverpassword']))->call('GET', '/pods/' . rawurlencode($id));
        $state = $pod['status'];
        $message = gpucloud_problem($service, $state);
        $display = static function ($value, $fallback = 'Unavailable') {
            return $value === '' || stripos($value, 'lium') !== false
                ? $fallback : htmlspecialchars($value, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
        };
        $html = '<dl><dt>State</dt><dd>' . $display($state) . '</dd>'
            . '<dt>GPU</dt><dd>' . $display($pod['gpu_count'] . ' × ' . $pod['gpu_name']) . '</dd>';
        if ($message) {
            return $html . '</dl><p class="alert alert-warning">' . $message . '</p>';
        }
        $ports = $pod['ports_mapping'];
        if (is_string($ports)) {
            $ports = json_decode($ports, true);
        }
        $mapped = [];
        foreach ((array) $ports as $internal => $external) {
            if (is_numeric($internal) && is_numeric($external)) {
                $mapped[] = (int) $internal . ' &rarr; ' . (int) $external;
            }
        }
        $ssh = $pod['ssh_connect_cmd'] ?: ($pod['starting_ssh_connect_cmd'] ?? '');
        return $html . '<dt>SSH</dt><dd><code>' . $display($ssh, $ssh ? 'Contact support for SSH access.' : 'Not ready yet')
            . '</code></dd><dt>Ports (container &rarr; public)</dt><dd>'
            . ($mapped ? implode(', ', $mapped) : 'None assigned yet') . '</dd></dl>';
    } catch (Throwable $e) {
        return '<p>Server details are unavailable. Please try again later or contact support.</p>';
    }
}

function gpucloud_UsageUpdate(array $params)
{
    $api = new GpuCloud($params['serverpassword']);
    $server = (int) $params['serverid'];
    try {
        $services = $counts = $active = [];
        $day = $today = gmdate('Y-m-d');
        foreach (Service::where('server', $server)->get() as $service) {
            $props = $service->serviceProperties;
            $order = json_decode($props->get('GPU Order') ?: '{}', true);
            if (isset($order['since'], $order['count'])) {
                $services[$service->id] = $service;
                $counts[$service->id] = $order['count'];
                $day = min($day, $order['since']);
            }
            if ($id = $props->get('GPU Pod ID')) {
                $active[$id] = $service;
            }
        }
        if ($active) {
            try {
                foreach ($api->call('GET', '/pods') as $pod) {
                    if (isset($active[$pod['id']])) {
                        gpucloud_problem($active[$pod['id']], $pod['status']);
                    }
                }
            } catch (Throwable $e) {
                logActivity("GPU Cloud server #$server could not refresh pod states. " . GpuCloudError::explain($e));
            }
        }
        // Hours follow the rental opening day. USD follows the billing day.
        // Rebuild both from first use, in disjoint inclusive windows of at most 366 days.
        $hours = $usd = [];
        while ($services && $day <= $today) {
            $end = min($today, gmdate('Y-m-d', strtotime("$day UTC +365 days")));
            $report = $api->call('GET', "/partners/me/rentals?group_by=customer_ref&since=$day&until=$end");
            foreach ($report['rows'] as $row) {
                $ref = $row['bucket'];
                if (isset($services[$ref])) {
                    $hours[$ref] = ($hours[$ref] ?? 0) + $row['gpu_hours'];
                    $usd[$ref] = ($usd[$ref] ?? 0) + $row['usd_billed'];
                }
            }
            $day = gmdate('Y-m-d', strtotime("$end UTC +1 day"));
        }
        foreach ($services as $ref => $service) {
            if (isset($hours[$ref])) {
                $service->serviceProperties->save(['GPU Usage' => sprintf(
                    '%.4f GPU-hours (about %.4f server-hours) · USD %.4f · through %s UTC',
                    $hours[$ref], $hours[$ref] / $counts[$ref], $usd[$ref], $today
                )]);
            }
        }
    } catch (Throwable $e) {
        logActivity("GPU Cloud server #$server could not import usage. " . GpuCloudError::explain($e));
    }
}

function gpucloud_AdminServicesTabFields(array $params)
{
    $service = $params['model'];
    $usage = $service->serviceProperties->get('GPU Usage') ?: 'No tagged usage imported yet';
    $currency = $service->client->currencyCode;
    $price = sprintf('%s %.2f (%s)', $currency, $service->recurringAmount, $service->billingCycle);
    try {
        $paid = Item::onlyServices()->where('relid', $service->id)
            ->whereHas('invoice', static fn ($query) => $query->paid())->sum('amount');
        $income = sprintf('%s %.2f', $currency, $paid);
    } catch (Throwable $e) {
        $income = 'Paid invoice lines unavailable';
    }
    return [
        'Supplier cost since first order' => htmlspecialchars($usage, ENT_QUOTES, 'UTF-8'),
        'Service lines on paid invoices' => htmlspecialchars($income, ENT_QUOTES, 'UTF-8'),
        'WHMCS recurring price' => htmlspecialchars($price, ENT_QUOTES, 'UTF-8'),
    ];
}
