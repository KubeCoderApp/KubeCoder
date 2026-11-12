package controllerclient

import (
	"bytes"
	"encoding/json"
	"net/http"
)

// ManifestCheckClient is the outbound surface-① client `kc env check` depends on. It is its own
// narrow interface so the check's CLI fakes exactly one method. *HTTPClient satisfies it.
type ManifestCheckClient interface {
	// CheckManifest issues POST {baseURL}/environments/{envId}/manifest-check with {repo, manifest}
	// and the self-action token as the bearer, returning the lifecycle verbs' classification: the
	// route answers restart's own composition refusals (it never returns an error — a transport
	// failure is folded into LifecycleResponse{Status: LifecycleTransport}).
	CheckManifest(envId, repo, manifest string) LifecycleResponse
}

// checkManifestRequest is the route's request body: the repository the manifest is checked as the
// primary repo of, and the file's text.
type checkManifestRequest struct {
	Repo     string `json:"repo"`
	Manifest string `json:"manifest"`
}

func (c *HTTPClient) CheckManifest(envId, repo, manifest string) LifecycleResponse {
	body, err := json.Marshal(checkManifestRequest{Repo: repo, Manifest: manifest})
	if err != nil {
		return LifecycleResponse{Status: LifecycleTransport, Err: err}
	}
	req, err := http.NewRequest(http.MethodPost, c.baseURL+"/environments/"+envId+"/manifest-check", bytes.NewReader(body))
	if err != nil {
		return LifecycleResponse{Status: LifecycleTransport, Err: err}
	}
	req.Header.Set("Authorization", "Bearer "+c.token)
	req.Header.Set("Content-Type", "application/json")

	resp, err := c.http.Do(req)
	if err != nil {
		return LifecycleResponse{Status: LifecycleTransport, Err: err}
	}
	defer resp.Body.Close()

	if resp.StatusCode/100 == 2 {
		return LifecycleResponse{Status: LifecycleOK}
	}
	return lifecycleFailure(resp)
}
