terraform {
  required_version = ">= 1.7"
  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 3.110"
    }
  }
}

provider "azurerm" {
  features {}
  # Uses az login / environment variables — no hardcoded credentials
}

resource "azurerm_resource_group" "main" {
  name     = var.resource_group_name
  location = var.location
}

module "storage" {
  source              = "./modules/storage"
  resource_group_name = azurerm_resource_group.main.name
  location            = var.location
  unique_suffix       = var.unique_suffix
}

module "search" {
  source              = "./modules/search"
  resource_group_name = azurerm_resource_group.main.name
  location            = var.location
  unique_suffix       = var.unique_suffix
}

module "keyvault" {
  source              = "./modules/keyvault"
  resource_group_name = azurerm_resource_group.main.name
  location            = var.location
  unique_suffix       = var.unique_suffix
  tenant_id           = var.tenant_id
  object_id           = var.object_id
}