# tfdoc

tfdoc shows the Terraform registry docs and schema for the exact provider versions in your `.terraform.lock.hcl`, in the terminal. It is for people and agents who write Terraform and want the real docs for a block and its fields without a browser.

```sh
uv tool install tfdoc

tfdoc resource.aws_eks_node_group      # docs for the version your lock file pins
tfdoc data.aws_iam_policy_document@6.72.0
tfdoc provider::aws::arn_parse --print # plain markdown, for agents and pipes
tfdoc ls aws eks                       # every address that contains "eks"
tfdoc sync                             # download every page for the locked providers
```
