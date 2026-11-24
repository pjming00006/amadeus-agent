# One place in the AWS console (Resource Groups & Tag Editor) that lists every
# resource belonging to this project, even in an account shared with others.
resource "aws_resourcegroups_group" "this" {
  name        = var.name
  description = "All resources tagged with Project ${var.name}" # AWS rejects '=' here

  resource_query {
    query = jsonencode({
      ResourceTypeFilters = ["AWS::AllSupported"]
      TagFilters = [{
        Key    = "Project"
        Values = [var.name]
      }]
    })
  }
}
