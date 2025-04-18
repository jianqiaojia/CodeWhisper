<!-- @template-type: runnable-guide -->
<!-- @feature: pr-creation -->
<!-- @commands: start-pr-creation -->

# Creating Pull Requests in UCM Repository

This guide outlines the streamlined process for creating pull requests (PRs) in the UCM repository using the ado-tools functions. When referenced with "@templates/ado_operations/create_pr.md", it will automatically execute the PR creation process step by step.

## How to Use

1. As Documentation: Read through this guide to understand the PR creation process
2. As Automation: Reference this template with "@templates/ado_operations/create_pr.md" to start automated PR creation

## Prerequisites

- Appropriate permissions to create PRs in the UCM repository
- Committed changes that you want to merge into the target branch
- Related work item in Azure DevOps (optional, but recommended for tracking)

## Step-by-Step Process

### 1. Determine Branch Information

- **Ask branch preference**: First, determine if using current branch or creating a new one
  ```javascript
  const branchAction = await askUser("Which branch would you like to use for the PR?", [
    "Use current branch",
    "Create new branch",
    "Switch to existing branch"
  ]);
  ```

- **Check current branch status**: Get current branch information
  ```
  git status
  ```

- **Handle branch selection**:
  ```javascript
  let targetBranch = "";
  
  // Based on user's branch preference
  if (branchAction === "Use current branch") {
    targetBranch = currentBranch; // Use current branch name
  }
  else if (branchAction === "Create new branch") {
    // Check for uncommitted changes before switching
    if (uncommittedChangesExist) {
      const stashChanges = await askUser("You have uncommitted changes. Would you like to stash them before switching branch?", ["Yes", "No"]);
      if (stashChanges === "Yes") {
        executeCommand("git stash save \"Temporary stash before branch creation\"");
      } else {
        // Alert and possibly abort
        console.log("Please commit or stash your changes before switching branches");
        return;
      }
    }
    
    // Get new branch name
    const newBranchName = await askUser("Enter new branch name:");
    executeCommand(`git checkout -b ${newBranchName}`);
    targetBranch = newBranchName;
    
    // Pop stash if needed
    if (stashChanges === "Yes") {
      executeCommand("git stash pop");
    }
  }
  else if (branchAction === "Switch to existing branch") {
    // Similar stash check as above
    // ...
    const existingBranch = await askUser("Enter existing branch name:");
    executeCommand(`git checkout ${existingBranch}`);
    targetBranch = existingBranch;
  }
  ```

- **Handle uncommitted changes in target branch**: After branch is determined
  ```javascript
  // Check if the selected/created branch has uncommitted changes
  executeCommand("git status");
  
  if (uncommittedChangesExist) {
    const answer = await askUser("Uncommitted changes detected in the target branch. Would you like to stage, commit, and push these changes before creating the PR?", ["Yes", "No"]);
    
    if (answer === "Yes") {
      const commitMessage = await askUser("Please provide a commit message:");
      executeCommand("git add .");
      executeCommand(`git commit -m "${commitMessage}"`);
      executeCommand(`git push origin ${targetBranch}`);
    }
    // If "No", continue with PR process without git operations
  }
  ```

### 2. Analyze Commit Information

- **Get commit history**: Review recent commits to understand changes
  ```
  git log -n 5 --pretty=format:"%h - %s (%an)" --no-merges
  ```
- **Summarize changes**: Based on commits, create a summary of changes for the PR
- **Identify modified files**: See which files were changed to help determine impacted components
  ```
  git diff --name-only HEAD~5..HEAD
  ```

### 3. Query or Create Work Item

- **Choose work item option**: Ask user whether to link existing work item or create new one
  ```javascript
  const workItemChoice = await askUser("Would you like to:", [
    "Link existing work item",
    "Create new work item from commit info"
  ]);

  let workItem;
  if (workItemChoice === "Link existing work item") {
    // Get existing work item details
    const workItemId = await askUser("Enter work item ID or URL:");
    workItem = await get_task_details({
      "taskIdOrUrl": workItemId
    });
  } else {
    // Create new work item using commit information
    const title = await askUser("Work item title:", commits[0].message); // Default to latest commit message
    const description = await askUser("Work item description:",
      `Changes made:\n${commits.map(c => `- ${c.message}`).join('\n')}`);
    const type = await askUser("Work item type:", ["Bug", "Feature", "Task"]);
    
    workItem = await create_work_item({
      "type": type,
      "title": title,
      "description": description,
      "componentPath": modifiedFiles.join(', ') // From step 2
    });
  }
  ```

- **Review work item content**: Extract relevant information from the work item (title, description, etc.)

### 4. Read the Current PR Template

- **Read template file**: Dynamically read the current template to ensure you're using the latest format
  ```javascript
  read_file({
    "path": "pull_request_template/branches/master.md"
  })
  ```
- This ensures that even if the template changes, you'll always use the most recent version

### 5. Generate PR Content

- **Automate content generation**: Combine commit history, work item details, and template to create a comprehensive PR description:

  ```javascript
  // Example helper function to generate PR content and title
  function generatePrContent(workItem, commits, modifiedFiles, template) {
    // Extract PR type from work item (Bug, Feature, etc.)
    const prType = workItem.type;
    
    // Generate formatted PR title with type prefix
    const prTitle = `[${prType}] ${workItem.title}`;
    
    // Determine impacted components from modified files
    const components = analyzeModifiedFiles(modifiedFiles);
    
    // Generate changes summary from commits
    const changesSummary = summarizeCommits(commits);
    
    // Return both the formatted title and description
    return {
      title: prTitle, // "[Bug] Fix login issue"
      description: template
        .replace('[PR_TYPE]', prType)
        .replace('[COMPONENTS]', components.join(', '))
        .replace('[PURPOSE]', workItem.description)
        .replace('[CHANGES]', changesSummary)
    };
  }
  ```

- **Key elements to include**:
  - PR title: Format as "[PR Type] Title" (e.g., "[Bug] Fix login issue" or "[Feature] Add dark mode")
  - PR type: Bug, Feature, Enhancement, etc. (based on work item type)
  - Impacted component(s): Which modules/services are affected (from modified files)
  - Purpose: Why this change is needed (from work item description)
  - Change description: What changed and how (from commit messages)
  - Before/After scenarios: How behavior changes (from acceptance criteria)

### 6. Confirm PR Information

- **Present draft PR content**: Show the user the generated PR information
- **Collect feedback**: Ask if any adjustments are needed before creation

### 7. Create Draft PR and Handle Description

- **Create PR**: Create the draft PR with basic information:

```javascript
// First generate PR content
const prContent = generatePrContent(workItem, commits, modifiedFiles, template);
const { title, description } = prContent;

// Store PR content for later use
let prUrl = "";
let prDescription = description;

// Create draft PR
const prResult = await create_draft_pr({
  "branchName": "your-branch-name",
  "title": title, // Format: "[PR Type] PR Title"
  "repoName": "UCM",
  "adoTaskId": "WORK_ITEM_ID" // Work item ID from step 3
});

prUrl = prResult.url; // Store URL for final output
```

Key parameters:
- `branchName`: Source branch name (current or selected)
- `title`: Generated PR title with format "[PR Type] PR Title" (e.g., "[Bug] Fix login issue")
- `repoName`: "UCM" for UCM repository
- `adoTaskId`: The work item ID to link

### 8. Publish the Draft PR

- **Use `publish_draft_pr` function** to make the PR available for review:

```javascript
publish_draft_pr({
  "prIdOrUrl": "https://msasg.visualstudio.com/Bing_Ads/_git/UCM/pullrequest/PR_ID"
})
```

### 9. Verify PR Status

- Confirm the PR is published successfully
- Verify work item linking is correct
- Check description formatting

### 10. Final Information

After all steps are completed successfully, output the PR information in this exact format:
```
Pull Request created and published successfully!

PR URL: {prUrl}

### START PR DESCRIPTION ###
```text
{prDescription}
```
### END PR DESCRIPTION ###

Steps to update description:
1. Open the PR URL in your browser
2. Click 'Edit' on the PR
3. Copy everything between the START and END markers above
4. Save the changes
```

IMPORTANT: When following this template:
- The PR description must be output as plain text between START/END markers
- Do not format as markdown or add any formatting characters
- Output exactly as shown above to allow easy copying of the description

## Example Workflow

### 1. Determine Branch Information

First, ask branch preference:
```
? Which branch would you like to use for the PR? Create new branch
```

Check current branch status:
```
> git status
On branch main
Your branch is up to date with 'origin/main'.
Changes not staged for commit:
  (use "git add <file>..." to update what will be committed)
  (use "git restore <file>..." to discard changes in working directory)
        modified:   src/js/components/XandrToken.js
```

Handle branch selection with uncommitted changes:
```
? You have uncommitted changes. Would you like to stash them before switching branch? Yes

> git stash save "Temporary stash before branch creation"
Saved working directory and index state On main: Temporary stash before branch creation

? Enter new branch name: feature/xandr-token-fix

> git checkout -b feature/xandr-token-fix
Switched to a new branch 'feature/xandr-token-fix'

> git stash pop
On branch feature/xandr-token-fix
Changes not staged for commit:
  (use "git add <file>..." to update what will be committed)
  (use "git restore <file>..." to discard changes in working directory)
        modified:   src/js/components/XandrToken.js
Dropped refs/stash@{0}
```

Handle uncommitted changes in new branch:
```
? Uncommitted changes detected in the target branch. Would you like to stage, commit, and push these changes before creating the PR? Yes
? Please provide a commit message: Fix XandrToken component to handle redirects properly

> git add .
> git commit -m "Fix XandrToken component to handle redirects properly"
[feature/xandr-token-fix 8d2e9f1] Fix XandrToken component to handle redirects properly
 1 file changed, 15 insertions(+), 3 deletions(-)

> git push origin feature/xandr-token-fix
```

### 2. Get Commit Information

```
> git log -n 3 --pretty=format:"%h - %s" --no-merges
a1b2c3d - Add DOMPurify configuration for columnid attribute
e4f5g6h - Fix Web.config for XandrToken redirect
i7j8k9l - Initial implementation
```

```
> git diff --name-only HEAD~3..HEAD
Web.config
src/js/utils/domPurify.js
src/js/components/XandrToken.js
```

### 3. Query or Create Work Item

Option 1 - Link existing work item:
```
? Would you like to: Link existing work item
? Enter work item ID or URL: https://msasg.visualstudio.com/Bing_Ads/_workitems/edit/9215225/

Existing work item details:
Title: Fix XandrToken 302 redirect issue
Description: Users are experiencing 302 redirects when clicking XandrToken links...
Type: Bug
```

(Alternative) Option 2 - Create new work item from commits:
```
? Would you like to: Create new work item from commit info
? Work item title: Fix XandrToken component to handle redirects properly
  Default from latest commit: Add DOMPurify configuration for columnid attribute

? Work item description: Changes made:
- Add DOMPurify configuration for columnid attribute
- Fix Web.config for XandrToken redirect
- Initial implementation

? Work item type: Bug

New work item created successfully:
ID: 9215226
Title: Fix XandrToken component to handle redirects properly
Type: Bug
Component Path: Web.config, src/js/utils/domPurify.js, src/js/components/XandrToken.js
```

### 4. Read Current Template

```javascript
read_file({
  "path": "pull_request_template/branches/master.md"
})
```

Response:
```
#What is the type of this PR?

- [ ] Bug
- [ ] Feature
...
```

### 5. Generate PR Content

Process the template and fill in based on gathered information:
- Replace `- [ ] Bug` with `- [x] Bug` based on work item type
- Fill in impacted component section
- Add purpose from work item description
- Add changes from commit messages
- Complete before/after scenarios

### 6. Create Draft PR

```javascript
// Generate PR content
const prContent = generatePrContent(workItem, commits, modifiedFiles, template);
const { title, description } = prContent;

// Store PR information for later
let prUrl = "";
let prDescription = description;

// Create draft PR
const prResult = await create_draft_pr({
  "branchName": "feature/add-dom-purify",
  "title": "[Bug] Fix XandrToken 302 redirect issue",
  "repoName": "UCM",
  "adoTaskId": "9215225"
});

prUrl = prResult.url;
```

### 7. Publish PR

```javascript
publish_draft_pr({
  "prIdOrUrl": prUrl
})
```

### 8. Verify PR Status

Verify that everything is correct:
```
✓ PR published successfully
✓ Work item #9215225 linked correctly
✓ All required fields present
```

### 9. Final Information

After verification completes, the system displays:
```
Pull Request created and published successfully!

PR URL: https://msasg.visualstudio.com/Bing_Ads/_git/UCM/pullrequest/5462764

Please update the PR description with the following content:
-------------------
# What is the type of this PR?

- [x] Bug
- [ ] Feature

## Impacted Component(s)
- XandrToken component
- Web.config configuration
- DOMPurify utilities

## Purpose
Users are experiencing 302 redirects when clicking XandrToken links...

## Changes
1. Added DOMPurify configuration for columnid attribute
2. Updated XandrToken component to handle redirects
3. Fixed Web.config configuration

## Before/After Scenarios
Before: Users encounter 302 redirects on XandrToken links
After: Links work correctly with proper redirect handling
-------------------

Steps to update description:
1. Open the PR URL in your browser
2. Click 'Edit' on the PR
3. Copy and paste the description content above
4. Save the changes
```

## Simplified Approach

For smaller changes or when you need to create a PR quickly, you can use this condensed workflow:

1. **Branch and Commits**: Ensure you're on the correct branch with all changes committed
2. **Generate PR Content**: Prepare minimal title and description
3. **Create and Update PR**: Create the PR and manually update description

```javascript
// Prepare minimal PR content
const prTitle = "[Feature] Brief description of your changes";
const description = `# What is the type of this PR?
- [x] Feature

## Impacted Component(s)
- List affected components

## Purpose
Brief explanation of the changes...

## Changes
1. Change 1
2. Change 2`;

// Create PR and get URL
const prResult = await create_draft_pr({
  "branchName": "your-branch-name",
  "title": prTitle,
  "repoName": "UCM",
  "adoTaskId": "WORK_ITEM_ID" // Optional, but recommended
});

// Show PR URL and description for manual update
console.log("PR created successfully!");
console.log("PR URL:", prResult.url);
console.log("\nPlease update your PR with this description:");
console.log("-------------------");
console.log(description);
console.log("-------------------");

// Steps to complete:
// 1. Open the PR URL in your browser
// 2. Click 'Edit' to update the description
// 3. Copy and paste the description above
// 4. Save changes
// 5. When ready, publish the PR:
await publish_draft_pr({
  "prIdOrUrl": prResult.url
});
```

This simplified approach provides a streamlined workflow while ensuring proper PR structure and work item linking.

## Best Practices

- Ensure commit messages are descriptive to help with PR content generation
- Keep work items updated with clear descriptions and acceptance criteria
- Use draft PRs for work-in-progress changes
- Respond promptly to review comments
- Always read the template file dynamically to ensure you're using the latest format

## Troubleshooting Common Issues

| Issue | Solution |
|-------|----------|
| **PR creation fails** | Verify branch exists both locally and remotely (`git push origin your-branch`) |
| **Work item linking error** | Ensure the work item ID is correct and you have access to it |
| **Template not found** | Check the path to the template file and your repository structure |
| **PR description formatting issues** | Preview markdown before publishing and check for special characters |
| **Authorization failures** | Ensure your Azure DevOps tokens are valid and have appropriate permissions |