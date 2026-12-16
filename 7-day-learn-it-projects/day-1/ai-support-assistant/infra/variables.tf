variable "resource_group_name" {
  default = "rg-ai-support-dev"
}
variable "location" {
  default = "eastus"
}
variable "unique_suffix" {
  description = "Short alphanumeric suffix for globally unique resource names"
}
variable "tenant_id" {
  description = "Azure AD tenant ID (from: az account show)"
}
variable "object_id" {
  description = "Your user/service principal object ID for Key Vault access"
}