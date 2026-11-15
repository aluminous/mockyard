package com.acme.fulfillment.api.dto;

import jakarta.validation.constraints.Min;
import jakarta.validation.constraints.NotBlank;

public record ShipmentItemDto(@NotBlank String sku, @Min(1) int quantity) {}
