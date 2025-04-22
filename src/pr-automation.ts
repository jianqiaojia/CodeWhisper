#!/usr/bin/env node
import { execSync } from 'child_process';
import * as fs from 'fs';
import * as path from 'path';

// MCP Tool type declarations
interface McpToolResponse<T> {
    content: {
        type: string;
        text: string;
    }[];
    isError?: boolean;
}

type McpToolArgs = {
    server_name: string;
    tool_name: string;
    arguments: Record<string, any>;
};

// Declare MCP tool function
declare function use_mcp_tool(args: McpToolArgs): Promise<string>;

interface AdoWorkItemResponse {
    id: string;
    title: string;
    type: string;
    description: string;
}

interface WorkItem {
    id: string;
    title: string;
    type: string;
    description: string;
}

interface PrResponse {
    url: string;
    id: string;
}

interface GitInfo {
    currentBranch: string;
    hasUncommittedChanges: boolean;
}

async function askUser(question: string, suggestions?: string[]): Promise<string> {
    console.log('\n' + question);
    if (suggestions) {
        console.log('Options:');
        suggestions.forEach((s, i) => console.log(`${i + 1}. ${s}`));
    }
    // In real implementation, this would use proper CLI input
    return new Promise(resolve => {
        // Simulating user input for now
        process.stdin.once('data', data => {
            resolve(data.toString().trim());
        });
    });
}

function getGitInfo(): GitInfo {
    try {
        const currentBranch = execSync('git rev-parse --abbrev-ref HEAD').toString().trim();
        const status = execSync('git status --porcelain').toString();
        return {
            currentBranch,
            hasUncommittedChanges: status.length > 0
        };
    } catch (error) {
        throw new Error(`Failed to get git info: ${error}`);
    }
}

async function handleBranchSetup(): Promise<string> {
    const gitInfo = getGitInfo();
    
    const branchAction = await askUser("Which branch would you like to use for the PR?", [
        "Use current branch",
        "Create new branch",
        "Switch to existing branch"
    ]);

    let targetBranch = gitInfo.currentBranch;
    
    if (branchAction === "2") { // Create new branch
        let stashChanges = "2"; // Default to "No"
        if (gitInfo.hasUncommittedChanges) {
            stashChanges = await askUser(
                "You have uncommitted changes. Would you like to stash them before switching branch?",
                ["Yes", "No"]
            );
            if (stashChanges === "1") {
                execSync('git stash save "Temporary stash before branch creation"');
            } else {
                throw new Error("Please commit or stash your changes before switching branches");
            }
        }
        
        const newBranchName = await askUser("Enter new branch name:");
        execSync(`git checkout -b ${newBranchName}`);
        targetBranch = newBranchName;
        
        if (stashChanges === "1") {
            execSync("git stash pop");
        }
    } else if (branchAction === "3") { // Switch to existing branch
        const existingBranch = await askUser("Enter existing branch name:");
        execSync(`git checkout ${existingBranch}`);
        targetBranch = existingBranch;
    }

    return targetBranch;
}

async function handleUncommittedChanges(branch: string): Promise<void> {
    const gitInfo = getGitInfo();
    if (gitInfo.hasUncommittedChanges) {
        const answer = await askUser(
            "Uncommitted changes detected. Would you like to stage, commit, and push these changes?",
            ["Yes", "No"]
        );
        
        if (answer === "1") {
            const commitMessage = await askUser("Please provide a commit message:");
            execSync("git add .");
            execSync(`git commit -m "${commitMessage}"`);
            execSync(`git push origin ${branch}`);
        }
    }
}

async function getCommitInfo(): Promise<{ messages: string[]; files: string[] }> {
    const log = execSync('git log -n 5 --pretty=format:"%s"').toString().split('\n');
    const files = execSync('git diff --name-only HEAD~5..HEAD').toString().split('\n');
    return { messages: log, files: files.filter(f => f.length > 0) };
}

async function handleWorkItem(): Promise<WorkItem> {
    const workItemChoice = await askUser("Would you like to:", [
        "Link existing work item",
        "Create new work item from commit info"
    ]);

    const { messages } = await getCommitInfo();

    if (workItemChoice === "1") {
        const workItemId = await askUser("Enter work item ID or URL:");
        try {
            const response = await use_mcp_tool({
                server_name: "ado-tools",
                tool_name: "get_task_details",
                arguments: {
                    taskIdOrUrl: workItemId
                }
            });
            const workItem = JSON.parse(response);
            return {
                id: workItemId,
                title: workItem.title,
                type: workItem.type,
                description: workItem.description
            };
        } catch (error) {
            throw new Error(`Failed to get work item details: ${error}`);
        }
    } else {
        const title = await askUser("Work item title:", [messages[0]]);
        const description = await askUser("Work item description:", [
            `Changes made:\n${messages.map(m => `- ${m}`).join('\n')}`
        ]);
        const type = await askUser("Work item type:", ["Bug", "Feature", "Task"]);
        
        try {
            const response = await use_mcp_tool({
                server_name: "ado-tools",
                tool_name: "create_workitem",
                arguments: {
                    type: type,
                    title: title,
                    description: description,
                    tags: ["auto-pr"]
                }
            });
            const newWorkItem = JSON.parse(response);
            return {
                id: newWorkItem.id,
                title: title,
                type: type,
                description: description
            };
        } catch (error) {
            throw new Error(`Failed to create work item: ${error}`);
        }
    }
}

function generatePrContent(workItem: WorkItem, template: string, commits: string[], files: string[]): string {
    let content = template;

    // Replace PR type checkbox
    const typePattern = new RegExp(`- \\[ \\] ${workItem.type}`);
    content = content.replace(typePattern, `- [x] ${workItem.type}`);

    // Add impacted components based on modified files
    const components = Array.from(new Set(files.map(f => path.dirname(f))));
    content = content.replace('*<Fill your category>*', components.join(', '));

    // Add purpose
    content = content.replace(
        '*Please describe what the purpose of this change or the root cause of this bug.*',
        workItem.description
    );

    // Add changes
    content = content.replace(
        '*Please describe this change.*',
        commits.join('\n')
    );

    return content;
}

async function main() {
    try {
        // 1. Handle branch setup
        const targetBranch = await handleBranchSetup();
        
        // 2. Handle any uncommitted changes
        await handleUncommittedChanges(targetBranch);
        
        // 3. Get commit information
        const { messages: commits, files } = await getCommitInfo();
        
        // 4. Handle work item
        const workItem = await handleWorkItem();
        
        // 5. Read PR template
        const template = fs.readFileSync(path.join(__dirname, '../master.md'), 'utf8');
        
        // 6. Generate PR content
        const prContent = generatePrContent(workItem, template, commits, files);
        
        // 7. Create draft PR using ADO tools
        const prTitle = `[${workItem.type}] ${workItem.title}`;
        console.log(`Creating draft PR: ${prTitle}`);
        
        const createPrResponse = await use_mcp_tool({
            server_name: "ado-tools",
            tool_name: "create_draft_pr",
            arguments: {
                branchName: targetBranch,
                title: prTitle,
                repoName: "UCM",
                adoTaskId: workItem.id
            }
        });
        
        const prResult = JSON.parse(createPrResponse) as PrResponse;
        console.log('\nDraft PR created successfully!');
        
        // 8. Publish PR using ADO tools
        await use_mcp_tool({
            server_name: "ado-tools",
            tool_name: "publish_draft_pr",
            arguments: {
                prIdOrUrl: prResult.url
            }
        });
        
        // 9. Display final information
        console.log('\nPull Request created and published successfully!');
        console.log(`\nPR URL: ${prResult.url}`);
        console.log('\n### START PR DESCRIPTION ###');
        console.log('```text');
        console.log(prContent);
        console.log('```');
        console.log('### END PR DESCRIPTION ###');
        console.log('\nSteps to update description:');
        console.log('1. Open the PR URL in your browser');
        console.log('2. Click \'Edit\' on the PR');
        console.log('3. Copy everything between the START and END markers above');
        console.log('4. Save the changes');
    } catch (error) {
        if (error instanceof Error) {
            console.error('Error:', error.message);
        } else {
            console.error('An unknown error occurred:', error);
        }
        process.exit(1);
    }
}

if (require.main === module) {
    main();
}