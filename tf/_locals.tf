locals {
    prefix = "patrick-cloud-${var.env}"
    tradier_token_param = "/patrick-cloud/${var.env}/tradier-token"
    schwab_api_secret   = "schwab/api"
    schwab_token_secret = "schwab/tokens"
    tags = {
        env        = var.env
        project    = "patrick-cloud"
        deployment = "terraform"
        repo       = "https://github.com/patrickoconnor80/patrick-cloud-stock-screener/tree/main/tf"
    }
}
