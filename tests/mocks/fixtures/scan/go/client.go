package jobs

import (
	"context"
	"fmt"
	"net/http"
)

func Health(base string) (*http.Response, error) {
	return http.Get(base + "/v1/health")
}

func Start(ctx context.Context, base, id string) (*http.Request, error) {
	return http.NewRequestWithContext(ctx, http.MethodPost, fmt.Sprintf("%s/v1/jobs/%s", base, id), nil)
}
