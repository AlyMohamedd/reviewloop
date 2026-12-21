# JSON schemas of custom resources

`scripts/check-chart.sh` validates the chart's rendered objects with kubeconform
(strict). Kubernetes' own kinds are covered by kubeconform's default schemas.
The custom resources the chart can render are not, so their schemas are kept
here and the check never needs the network:

| File | Resource | Rendered when |
|---|---|---|
| `servicemonitor_v1.json` | `monitoring.coreos.com/v1` ServiceMonitor | `metrics.serviceMonitor.enabled` |
| `scaledobject_v1alpha1.json` | `keda.sh/v1alpha1` ScaledObject | `autoscaling.enabled` |
| `triggerauthentication_v1alpha1.json` | `keda.sh/v1alpha1` TriggerAuthentication | `autoscaling.enabled` |

Source: [datreeio/CRDs-catalog](https://github.com/datreeio/CRDs-catalog) (MIT licence),
commit `6e41066928e40c53fca051e347546547ec96bb43`, files
`monitoring.coreos.com/servicemonitor_v1.json`, `keda.sh/scaledobject_v1alpha1.json` and `keda.sh/triggerauthentication_v1alpha1.json`. To update one, download the same
path at a newer commit, replace the file and note the commit here.
