locals {
  # The same settings for every site, so a route is only ever a hostname and an origin.
  # Each timeout is the longest any route had before they were made the same.
  http_origin = {
    no_tls_verify          = true # origins serve a self-signed certificate
    http2_origin           = true
    connect_timeout        = 1800
    tls_timeout            = 600
    tcp_keep_alive         = 600
    keep_alive_timeout     = 1800
    keep_alive_connections = 600
  }

  # Who gets in, and how they sign in: the same for every published site.
  access_session    = "730h"
  founders_group    = "1ddc91a4-287b-488c-8d7e-529479a9ea64" # Access group, managed in the dashboard
  identity_provider = "d64aecc5-00f5-439f-a87a-ce249fe4c347" # Google: the one sign-in method offered, except on var.email_code_hosts

  hostnames = sort(keys(var.routes))
  # Hostnames in this root's zone: the apex and anything under it.
  published = toset([
    for hostname in local.hostnames : hostname
    if hostname == var.zone_name || endswith(hostname, ".${var.zone_name}")
  ])
}

resource "cloudflare_zero_trust_tunnel_cloudflared" "this" {
  account_id = var.account_id
  name       = var.name
  config_src = "cloudflare"
}

resource "cloudflare_zero_trust_tunnel_cloudflared_config" "this" {
  account_id = var.account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.this.id
  config = {
    ingress = concat(
      [
        for hostname in local.hostnames : {
          hostname       = hostname
          service        = var.routes[hostname]
          origin_request = local.http_origin
        } if startswith(var.routes[hostname], "http")
      ],
      # Other protocols (rdp://) take none of the HTTP origin settings.
      [
        for hostname in local.hostnames : {
          hostname       = hostname
          service        = var.routes[hostname]
          origin_request = {}
        } if !startswith(var.routes[hostname], "http")
      ],
      [{ service = "http_status:404" }],
    )
  }

  # A hostname is reachable once it has both a route and a DNS record. Neither exists
  # until its Access application does.
  depends_on = [cloudflare_zero_trust_access_application.this]
}

resource "cloudflare_zero_trust_access_application" "this" {
  for_each = local.published

  account_id       = var.account_id
  name             = each.value
  type             = "self_hosted"
  domain           = each.value
  destinations     = [{ type = "public", uri = each.value }]
  session_duration = local.access_session
  # One sign-in method, so skip the chooser. Hosts in var.email_code_hosts offer two.
  allowed_idps = concat(
    [local.identity_provider],
    contains(var.email_code_hosts, each.value) ? [cloudflare_zero_trust_access_identity_provider.email_code.id] : [],
  )
  auto_redirect_to_identity  = !contains(var.email_code_hosts, each.value)
  http_only_cookie_attribute = true
  enable_binding_cookie      = false
  options_preflight_bypass   = false
  policies = contains(var.email_code_hosts, each.value) ? [
    { id = cloudflare_zero_trust_access_policy.founders_google.id, precedence = 1 },
    { id = cloudflare_zero_trust_access_policy.founder_emails.id, precedence = 2 },
  ] : [{ id = cloudflare_zero_trust_access_policy.founders.id, precedence = 1 }]
}

# Cloudflare emails a one-time code to the address typed in, if a policy lets that address in.
resource "cloudflare_zero_trust_access_identity_provider" "email_code" {
  account_id = var.account_id
  name       = "Emailed code"
  type       = "onetimepin"
  config     = {}

  lifecycle {
    precondition {
      condition     = length(local.accept_any_login) == 0
      error_message = "These Access applications accept every login method, so they would accept the emailed code too: ${join(", ", local.accept_any_login)}. Set allowed_idps to Google on each: in terraform/cloudflare/whistlebird.tf if it is there, otherwise in the Cloudflare dashboard."
    }
  }
}

# Every Access application in the account, including those this module does not manage.
data "cloudflare_zero_trust_access_applications" "all" {
  account_id = var.account_id
}

locals {
  # Lets people in, but names no login method, which Cloudflare reads as "all of them".
  accept_any_login = sort([
    for app in data.cloudflare_zero_trust_access_applications.all.result : "${app.name} (${app.domain})"
    if length(coalesce(app.allowed_idps, [])) == 0 && anytrue([for p in coalesce(app.policies, []) : p.decision == "allow"])
  ])
}

# Paths that skip Access (var.public_paths): their own application, more specific than the
# host's, with a bypass policy. Only paths on hosts this module publishes.
resource "cloudflare_zero_trust_access_application" "public" {
  for_each = toset([
    for entry in var.public_paths : entry
    if contains(local.published, split("/", entry)[0])
  ])

  account_id                = var.account_id
  name                      = "Public: ${each.value}"
  type                      = "self_hosted"
  domain                    = each.value
  destinations              = [{ type = "public", uri = each.value }]
  session_duration          = local.access_session
  auto_redirect_to_identity = false
  options_preflight_bypass  = false
  policies                  = [{ id = cloudflare_zero_trust_access_policy.public.id, precedence = 1 }]
}

resource "cloudflare_zero_trust_access_policy" "public" {
  account_id = var.account_id
  name       = "Public path (no sign-in)"
  decision   = "bypass"
  include    = [{ everyone = {} }]
}

resource "cloudflare_zero_trust_access_policy" "founders" {
  account_id       = var.account_id
  name             = "Founder access"
  decision         = "allow"
  session_duration = "168h"
  include          = [{ group = { id = local.founders_group } }]
}

# The two ways into var.email_code_hosts. Each needs its own login method, so the group only ever
# lets in a Google sign-in, and the emailed code only ever works for var.founder_emails.
resource "cloudflare_zero_trust_access_policy" "founders_google" {
  account_id       = var.account_id
  name             = "Founder access (Google)"
  decision         = "allow"
  session_duration = "168h"
  include          = [{ group = { id = local.founders_group } }]
  require          = [{ login_method = { id = local.identity_provider } }]
}

resource "cloudflare_zero_trust_access_policy" "founder_emails" {
  account_id       = var.account_id
  name             = "Founder emails"
  decision         = "allow"
  session_duration = "168h"
  include          = [for address in var.founder_emails : { email = { email = address } }]
  require          = [{ login_method = { id = cloudflare_zero_trust_access_identity_provider.email_code.id } }]
}

resource "cloudflare_dns_record" "this" {
  for_each = local.published

  zone_id = var.zone_id
  name    = each.value
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.this.id}.cfargotunnel.com"
  proxied = true
  ttl     = 1

  depends_on = [cloudflare_zero_trust_access_application.this]
}
