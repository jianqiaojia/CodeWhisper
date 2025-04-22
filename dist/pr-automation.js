#!/usr/bin/env node
"use strict";
var __createBinding = (this && this.__createBinding) || (Object.create ? (function(o, m, k, k2) {
    if (k2 === undefined) k2 = k;
    var desc = Object.getOwnPropertyDescriptor(m, k);
    if (!desc || ("get" in desc ? !m.__esModule : desc.writable || desc.configurable)) {
      desc = { enumerable: true, get: function() { return m[k]; } };
    }
    Object.defineProperty(o, k2, desc);
}) : (function(o, m, k, k2) {
    if (k2 === undefined) k2 = k;
    o[k2] = m[k];
}));
var __setModuleDefault = (this && this.__setModuleDefault) || (Object.create ? (function(o, v) {
    Object.defineProperty(o, "default", { enumerable: true, value: v });
}) : function(o, v) {
    o["default"] = v;
});
var __importStar = (this && this.__importStar) || (function () {
    var ownKeys = function(o) {
        ownKeys = Object.getOwnPropertyNames || function (o) {
            var ar = [];
            for (var k in o) if (Object.prototype.hasOwnProperty.call(o, k)) ar[ar.length] = k;
            return ar;
        };
        return ownKeys(o);
    };
    return function (mod) {
        if (mod && mod.__esModule) return mod;
        var result = {};
        if (mod != null) for (var k = ownKeys(mod), i = 0; i < k.length; i++) if (k[i] !== "default") __createBinding(result, mod, k[i]);
        __setModuleDefault(result, mod);
        return result;
    };
})();
var __awaiter = (this && this.__awaiter) || function (thisArg, _arguments, P, generator) {
    function adopt(value) { return value instanceof P ? value : new P(function (resolve) { resolve(value); }); }
    return new (P || (P = Promise))(function (resolve, reject) {
        function fulfilled(value) { try { step(generator.next(value)); } catch (e) { reject(e); } }
        function rejected(value) { try { step(generator["throw"](value)); } catch (e) { reject(e); } }
        function step(result) { result.done ? resolve(result.value) : adopt(result.value).then(fulfilled, rejected); }
        step((generator = generator.apply(thisArg, _arguments || [])).next());
    });
};
Object.defineProperty(exports, "__esModule", { value: true });
const child_process_1 = require("child_process");
const fs = __importStar(require("fs"));
const path = __importStar(require("path"));
function askUser(question, suggestions) {
    return __awaiter(this, void 0, void 0, function* () {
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
    });
}
function getGitInfo() {
    try {
        const currentBranch = (0, child_process_1.execSync)('git rev-parse --abbrev-ref HEAD').toString().trim();
        const status = (0, child_process_1.execSync)('git status --porcelain').toString();
        return {
            currentBranch,
            hasUncommittedChanges: status.length > 0
        };
    }
    catch (error) {
        throw new Error(`Failed to get git info: ${error}`);
    }
}
function handleBranchSetup() {
    return __awaiter(this, void 0, void 0, function* () {
        const gitInfo = getGitInfo();
        const branchAction = yield askUser("Which branch would you like to use for the PR?", [
            "Use current branch",
            "Create new branch",
            "Switch to existing branch"
        ]);
        let targetBranch = gitInfo.currentBranch;
        if (branchAction === "2") { // Create new branch
            let stashChanges = "2"; // Default to "No"
            if (gitInfo.hasUncommittedChanges) {
                stashChanges = yield askUser("You have uncommitted changes. Would you like to stash them before switching branch?", ["Yes", "No"]);
                if (stashChanges === "1") {
                    (0, child_process_1.execSync)('git stash save "Temporary stash before branch creation"');
                }
                else {
                    throw new Error("Please commit or stash your changes before switching branches");
                }
            }
            const newBranchName = yield askUser("Enter new branch name:");
            (0, child_process_1.execSync)(`git checkout -b ${newBranchName}`);
            targetBranch = newBranchName;
            if (stashChanges === "1") {
                (0, child_process_1.execSync)("git stash pop");
            }
        }
        else if (branchAction === "3") { // Switch to existing branch
            const existingBranch = yield askUser("Enter existing branch name:");
            (0, child_process_1.execSync)(`git checkout ${existingBranch}`);
            targetBranch = existingBranch;
        }
        return targetBranch;
    });
}
function handleUncommittedChanges(branch) {
    return __awaiter(this, void 0, void 0, function* () {
        const gitInfo = getGitInfo();
        if (gitInfo.hasUncommittedChanges) {
            const answer = yield askUser("Uncommitted changes detected. Would you like to stage, commit, and push these changes?", ["Yes", "No"]);
            if (answer === "1") {
                const commitMessage = yield askUser("Please provide a commit message:");
                (0, child_process_1.execSync)("git add .");
                (0, child_process_1.execSync)(`git commit -m "${commitMessage}"`);
                (0, child_process_1.execSync)(`git push origin ${branch}`);
            }
        }
    });
}
function getCommitInfo() {
    return __awaiter(this, void 0, void 0, function* () {
        const log = (0, child_process_1.execSync)('git log -n 5 --pretty=format:"%s"').toString().split('\n');
        const files = (0, child_process_1.execSync)('git diff --name-only HEAD~5..HEAD').toString().split('\n');
        return { messages: log, files: files.filter(f => f.length > 0) };
    });
}
function handleWorkItem() {
    return __awaiter(this, void 0, void 0, function* () {
        const workItemChoice = yield askUser("Would you like to:", [
            "Link existing work item",
            "Create new work item from commit info"
        ]);
        const { messages } = yield getCommitInfo();
        if (workItemChoice === "1") {
            const workItemId = yield askUser("Enter work item ID or URL:");
            try {
                const response = yield use_mcp_tool({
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
            }
            catch (error) {
                throw new Error(`Failed to get work item details: ${error}`);
            }
        }
        else {
            const title = yield askUser("Work item title:", [messages[0]]);
            const description = yield askUser("Work item description:", [
                `Changes made:\n${messages.map(m => `- ${m}`).join('\n')}`
            ]);
            const type = yield askUser("Work item type:", ["Bug", "Feature", "Task"]);
            try {
                const response = yield use_mcp_tool({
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
            }
            catch (error) {
                throw new Error(`Failed to create work item: ${error}`);
            }
        }
    });
}
function generatePrContent(workItem, template, commits, files) {
    let content = template;
    // Replace PR type checkbox
    const typePattern = new RegExp(`- \\[ \\] ${workItem.type}`);
    content = content.replace(typePattern, `- [x] ${workItem.type}`);
    // Add impacted components based on modified files
    const components = Array.from(new Set(files.map(f => path.dirname(f))));
    content = content.replace('*<Fill your category>*', components.join(', '));
    // Add purpose
    content = content.replace('*Please describe what the purpose of this change or the root cause of this bug.*', workItem.description);
    // Add changes
    content = content.replace('*Please describe this change.*', commits.join('\n'));
    return content;
}
function main() {
    return __awaiter(this, void 0, void 0, function* () {
        try {
            // 1. Handle branch setup
            const targetBranch = yield handleBranchSetup();
            // 2. Handle any uncommitted changes
            yield handleUncommittedChanges(targetBranch);
            // 3. Get commit information
            const { messages: commits, files } = yield getCommitInfo();
            // 4. Handle work item
            const workItem = yield handleWorkItem();
            // 5. Read PR template
            const template = fs.readFileSync(path.join(__dirname, '../master.md'), 'utf8');
            // 6. Generate PR content
            const prContent = generatePrContent(workItem, template, commits, files);
            // 7. Create draft PR using ADO tools
            const prTitle = `[${workItem.type}] ${workItem.title}`;
            console.log(`Creating draft PR: ${prTitle}`);
            const createPrResponse = yield use_mcp_tool({
                server_name: "ado-tools",
                tool_name: "create_draft_pr",
                arguments: {
                    branchName: targetBranch,
                    title: prTitle,
                    repoName: "UCM",
                    adoTaskId: workItem.id
                }
            });
            const prResult = JSON.parse(createPrResponse);
            console.log('\nDraft PR created successfully!');
            // 8. Publish PR using ADO tools
            yield use_mcp_tool({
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
        }
        catch (error) {
            if (error instanceof Error) {
                console.error('Error:', error.message);
            }
            else {
                console.error('An unknown error occurred:', error);
            }
            process.exit(1);
        }
    });
}
if (require.main === module) {
    main();
}
