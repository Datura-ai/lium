# GPU Cloud for WHMCS

Sell a GPU service from your own WHMCS storefront. You set the retail price. The module rents the cheapest eligible Lium offer, shows access details in your client area, and puts supplier cost on the admin service page.

Customers get root inside a Docker container. This product does not include a VM, a dedicated IP or root on the physical host. Public ports 80 and 443 are unavailable directly. The client area shows the actual public port for each mapped container port.

## Install in ten steps

1. Copy `modules/servers/gpucloud/gpucloud.php` into the matching directory under your WHMCS root. The sample uses PHP 8 with cURL and JSON for both web and cron. No hooks, templates or Composer packages are needed.
2. Create a [Lium API key](https://docs.lium.io/pod-users/api-keys.md) for the funded account that will pay for rentals. Use `read`, `rent` and `manage`. Account visibility includes billing for removed pods. Keep the numeric service ID namespace unique on this account.
3. In **Configuration → System Settings → Servers**, click **Add New Server**. Choose **GPU Cloud**. Use **Go to Advanced Mode** if needed. Give the server your own name and hostname. The module always connects to `https://lium.io/api` over HTTPS.
4. Paste the key into the server’s encrypted **Password** field. Leave the access hash empty. **Test Connection** reads the account without renting. Save and enable the server.
5. Create a server group containing that server. This connects your product to the account and gives the daily usage job a server to process.
6. In **Products/Services**, create a product of type **Other**. Set your shop name, description, recurring price and billing cycle. Use your own welcome email with a link to the service page. SSH access may still be starting when that email arrives.
7. Under **Module Settings**, select **GPU Cloud** and the server group. Fill in the options below and choose when WHMCS should run **Create**, for example after first payment. Create places a paid order.
8. In the product’s **Custom Fields**, add a **Text Area** named exactly `SSH Public Key`. Select **Required Field** and **Show on Order Form**. Ask for one OpenSSH public key on one line. The module strips its trailing comment. Customers keep the private key.
9. Add four **Admin Only** product fields. Use **Text Box** for `GPU Pod ID` and `GPU Alert`, and **Text Area** for `GPU Order` and `GPU Usage`. Leave **Required Field**, **Show on Order Form** and **Show on Invoice** off for these four. Save the product.
10. Enable **Update Usage Statistics** in **Automation Settings** and run the normal WHMCS cron. Choose the staff recipients for system emails. The daily import and customer page can both notify staff of a failure.

## Module settings

- **GPU model** accepts an exact `machine_name`, `gpu_class` or `gpu_class_display` from the [public listing](https://lium.io/api/executors?view=summary), ignoring case. A class can cover multiple hardware variants.
- **GPU count** defaults to `1`. It is the number of GPUs to rent. A larger node qualifies if it has enough free GPUs and supports that split for SSH.
- **Maximum USD per GPU-hour** is a required decimal such as `1.20`. Two GPUs at this rate cost up to USD 2.40 per hour for compute at checkout. The module compares ongoing rates, excluding temporary first-rental discounts.
- **Tier** defaults to **Secure**. Secure is meant to stay on the same GPUs. **FLEX** can move to equivalent GPUs and interrupt work. **Spot** includes native Spot nodes and separately priced Spot offers on Secure nodes. The provider can end a rental early. Spot can end at any time. Local data may be lost after a move or termination.
- **Docker image or template ID** accepts a public image reference such as `ubuntu:24.04` or a template UUID. An image becomes a Dockerfile with one `FROM` line. Use a template for custom ports, environment variables or a startup command.
- **Allowed countries** accepts comma-separated two-letter codes such as `US,CA`. Blank allows all locations. With a list, nodes without a country code cannot match.
- **Minimum reliability score** uses the listing’s `reliability_score` on the 0–100 scale. The default `0` includes unscored nodes. Nodes with frequent rental failures, a removal date or an open maintenance notice are always skipped.

## How orders work

**Create** saves the selected offer in `GPU Order` before sending the rent request. It tags the rental with the numeric WHMCS service ID. A click after success reuses `GPU Pod ID`. Overlapping clicks use the same idempotency key. An empty market or a price refusal leaves the service unprovisioned. The module skips Secure offers that would displace a running Spot rental.

The API allows a one-cent increase above the submitted expected price. To hold the listed rate, the module submits the quote minus USD 0.01 per GPU-hour. At USD 0.01 or less the API cannot express that ceiling with a positive value, so Create reports the issue without renting. This controls the initial compute rate. The account can incur other charges, and rates or placement can change later.

A lost response triggers a search for the saved pod name. If the result stays unclear, **Create** looks again on the next invocation before it can resend the order. Keep the original product settings and public key for that retry. Do not rename an unresolved pod. A missing or ambiguous result is reported to staff. The module never chooses another offer automatically after an uncertain result.

**Reboot** is available to staff and customers. It stops running processes. **Terminate** requests deletion and clears the local link on acceptance or when the pod is already gone. Deletion can finish asynchronously. **Suspend** and **Unsuspend** report that there is no pause. They leave the pod alone, so keeping it continues to cost money even on an overdue service. Decide in your WHMCS automation settings when an overdue service is terminated.

## What people see

Customers see state, GPU model and count, SSH and container-to-public port mappings. A connection that requires a supplier-branded gateway displays a support message. Raw API errors, account details and supplier prices stay out of the client view. Product names, server records, theme output and emails belong to your shop.

For `BROKEN`, `FAILED` and `CREATION_FAILED`, the customer sees a short explanation in place of stale access details. WHMCS records the change in the Activity Log and requests a system email for staff. The alert resets when a healthy or transitional state is observed. A failed SSH check can recover and billing may resume. The module does not order a replacement, issue a refund, configure backups or enable Jupyter. Automatic placement on a different node after a failed start is disabled.

The admin service page shows cumulative GPU-hours, estimated server-hours and supplier USD beside the service line amounts on paid invoices and the recurring price. WHMCS amounts use the client’s currency. Paid lines exclude separate adjustments and do not measure net cash or profit. There is no currency conversion. Server-hours divide GPU-hours by the ordered count and assume a constant count for that service. The daily import replaces the last snapshot and leaves invoices, disk and bandwidth counters unchanged. The date shown is the latest successful import containing that service. The module does not bill your customers by the hour.

On 27 December 2026 this sample ran once against the live API with one GPU: connection test, create, a second create, SSH login, reboot, usage import and termination. WHMCS itself was replaced by small stand-ins, and 32 more cases such as lost answers, price rises and an empty market ran against a simulation. It has not run inside a WHMCS installation yet, and no staff email has been sent. Try it on a test product first.

## MIT License

Copyright (c) 2026 GPU Cloud contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
