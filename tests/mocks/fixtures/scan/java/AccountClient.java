import org.springframework.web.client.RestTemplate;
import org.springframework.web.reactive.function.client.WebClient;

class AccountClient {
    RestTemplate restTemplate;
    WebClient webClient;
    String baseUrl;

    Account get(String id) {
        return restTemplate.getForObject(baseUrl + "/v1/accounts/{id}", Account.class, id);
    }

    void create(Account a) {
        webClient.post()
            .uri("/v1/accounts")
            .bodyValue(a)
            .retrieve();
    }
}
