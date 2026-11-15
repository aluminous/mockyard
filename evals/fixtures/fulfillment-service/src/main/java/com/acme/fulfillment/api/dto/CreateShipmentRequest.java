package com.acme.fulfillment.api.dto;

import jakarta.validation.Valid;
import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.NotEmpty;
import jakarta.validation.constraints.NotNull;
import java.util.List;

public record CreateShipmentRequest(
        @NotBlank String orderId,
        @NotEmpty(message = "must not be empty") List<@Valid ShipmentItemDto> items,
        @NotNull @Valid AddressDto address) {}
