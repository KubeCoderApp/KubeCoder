package controllerclient

import (
	"encoding/json"
	"net/http"
)

// ImageDriftClient is the image-drift self-read `kc env describe` adds to its EnvReadClient: which of
// this env's images are older than their tag resolves to now. *HTTPClient satisfies it.
type ImageDriftClient interface {
	// ImageDrift issues GET {baseURL}/environments/{envId}/image-drift with the self-action token as
	// the bearer (the same `read` self-action as SelfRead). It never returns an error.
	ImageDrift(envId string) ImageDriftResponse
}

// The two values of a ComposedImage's Kind: what in the pod's spec carries the image.
const (
	ImageCarrierContainer   = "container"
	ImageCarrierImageVolume = "image-volume"
)

// ComposedImage is the worker-local decode of one `stale` entry: a container or an image volume,
// named as the pod's spec names it, whose catalog image — the repository and tag its catalog entry
// wrote, never a digest — now resolves to another digest than the one the pod was composed at.
type ComposedImage struct {
	Kind  string `json:"kind"`
	Name  string `json:"name"`
	Image string `json:"image"`
}

// ImageDriftResponse is ImageDrift's answer. OK is a decoded 200, and Stale its `stale` list; every
// other outcome — a transport failure, the client's timeout, any non-2xx (an older controller's 404
// included) or a malformed body — leaves OK false, and the caller then has nothing to report. The
// `unchecked` list is not decoded: an image whose tag got no answer is no verdict either way.
type ImageDriftResponse struct {
	OK    bool
	Stale []ComposedImage
}

// imageDrift is the tolerant decode target for the route's 200.
type imageDrift struct {
	Stale []ComposedImage `json:"stale"`
}

func (c *HTTPClient) ImageDrift(envId string) ImageDriftResponse {
	req, err := http.NewRequest(http.MethodGet, c.baseURL+"/environments/"+envId+"/image-drift", nil)
	if err != nil {
		return ImageDriftResponse{}
	}
	req.Header.Set("Authorization", "Bearer "+c.token)

	resp, err := c.http.Do(req)
	if err != nil {
		return ImageDriftResponse{}
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return ImageDriftResponse{}
	}
	var out imageDrift
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return ImageDriftResponse{}
	}
	return ImageDriftResponse{OK: true, Stale: out.Stale}
}
