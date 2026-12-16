resource "azurerm_search_service" "main" {
  name                = "srch-ai-support-dev-${var.unique_suffix}"
  resource_group_name = var.resource_group_name
  location            = var.location
  sku                 = "free" # one free service per subscription

  local_authentication_enabled = false # Entra ID (RBAC) only, no admin keys
}
